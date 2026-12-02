import time
from datetime import date

from kombu.exceptions import OperationalError

from django.contrib import messages
from django.db import transaction
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from allianceauth.authentication.models import CharacterOwnership
from allianceauth.eveonline.models import EveCharacter, EveCorporationInfo

from . import __version__, contacts, contract_details, killmails, progress
from . import snapshot as snapshots
from .forms import SpyConfigurationForm
from .hostiles import save_sources, source_rows
from .markers import (
    BLUE_KILLS,
    CAPITAL_CONTRACTS,
    CONTACTS,
    CONTRACTS,
    CORP_CHANGES,
    KINDS,
    LABELS,
    MAILS,
    MEMBERSHIP,
    OWNER_CHANGES,
    WALLET,
    corptools_installed,
    million,
    own_kill,
    worth_counting,
)
from .models import (
    IGNORED_COUNTERPARTS,
    KILL_NOTE_LENGTH,
    BlueKill,
    ContactSource,
    FindingReview,
    ReviewLog,
    SpyConfiguration,
    SweepStats,
)
from .network import fill_birthdays
from .permissions import (
    APP_PERMISSIONS,
    MANAGE_SETTINGS,
    VIEW_OWN_CORPORATION,
    VIEW_SUSPECTS,
    all_permissions_required,
    any_permission_required,
    own_corporation_id,
    sees_corporation,
)
from .tasks import update_snapshot

# which page of the app this is, shown under its name
LOCATIONS = {
    "eos_spy_network/corporations.html": _("Markers"),
    "eos_spy_network/corporation.html": _("Suspects"),
    "eos_spy_network/network.html": _("Network"),
    "eos_spy_network/network_corporation.html": _("Network"),
    "eos_spy_network/network_search.html": _("Network search"),
    "eos_spy_network/settings.html": _("Settings"),
    "eos_spy_network/statistics.html": _("Statistics"),
    "eos_spy_network/log.html": _("Log"),
}

NAV_MARKERS = "markers"
NAV_NETWORK = "network"
NAV_SETTINGS = "settings"
NAV_STATISTICS = "statistics"
NAV_LOG = "log"

# the sub-tabs of the settings page; the first opens unless another is asked for
TAB_ALLIANCE = "alliance"
TAB_SOURCES = "sources"
TAB_MARKERS = "markers"
TAB_KILLS = "kills"
TAB_CONTACTS = "contacts"
TAB_MEMBERSHIP = "membership"
TAB_CORP_CHANGES = "corp_changes"
TAB_OWNER_CHANGES = "owner_changes"
TAB_MAILS = "mails"
TAB_WALLET = "wallet"
TAB_CONTRACTS = "contracts"
SETTINGS_TABS = (
    TAB_ALLIANCE, TAB_SOURCES, TAB_MARKERS, TAB_KILLS, TAB_MEMBERSHIP, TAB_CORP_CHANGES, TAB_OWNER_CHANGES,
    TAB_CONTACTS, TAB_MAILS, TAB_WALLET, TAB_CONTRACTS,
)


def _render(request, template, context=None, nav=None, started=None):
    return render(
        request,
        template,
        {
            "version": __version__,
            "location": LOCATIONS.get(template, ""),
            "nav": nav,
            "aa_contacts_installed": contacts.is_installed(),
            # how long the view took to get its data, for the footer
            "page_ms": round((time.perf_counter() - started) * 1000) if started else None,
            **(context or {}),
        },
    )


@any_permission_required(*APP_PERMISSIONS)
def index(request):
    # the first page the viewer may open
    if request.user.has_perm(VIEW_SUSPECTS):
        return redirect("eos_spy_network:corporations")
    corporation_id = own_corporation_id(request.user)
    if corporation_id is not None:
        return redirect("eos_spy_network:corporation", corporation_id)
    return redirect("eos_spy_network:settings")


def _notices(config) -> dict:
    """What keeps the markers from being complete, for the notices above the pages."""
    sources = list(ContactSource.objects.order_by("kind", "name"))
    tokens = contacts.token_states([(source.kind, source.entity_id) for source in sources])
    # without a token or before aa-contacts' first run they add no hostiles
    unread = [
        source
        for source in sources
        if (source.kind, source.entity_id) not in tokens
        or tokens[(source.kind, source.entity_id)].contacts_modified is None
    ]
    return {
        "config": config,
        "corptools_installed": corptools_installed(),
        "source_count": len(sources),
        "sources_without_contacts": unread,
        # a running recalculation shows its bar instead of the button
        "progress": progress.current(),
    }


def _snapshot(config):
    """The stored result, or None while there is none for the configured Alliance."""
    current = snapshots.current()
    # after a change of the Alliance the stored result is of the old one until recalculated
    if current is None or not config.alliance or current.data.get("alliance_id") != config.alliance.alliance_id:
        return None
    return current


def _report(config) -> snapshots.Report | None:
    current = _snapshot(config)
    if current is None:
        return None
    disabled = config.disabled_markers or ()
    reviews = {} if BLUE_KILLS in disabled else snapshots.kill_reviews(config.alliance.alliance_id)
    findings = snapshots.finding_reviews(config.alliance.alliance_id)
    highlights = {int(eve_id) for eve_id in config.highlight_counterparts or ()}
    return snapshots.Report(current, disabled, reviews, findings, highlights)


def open_mains(corporation_id=None) -> int:
    """Mains with a marker not switched off nor cleared, as the Corporation pages list them; the menu badge.

    ``corporation_id`` counts that Corporation only, for a CEO who sees no other.
    """
    report = _report(SpyConfiguration.get_solo())
    if report is None:
        return 0
    # an account shows on its main's page and on every page one of its alts visits: count it once
    return len(
        {
            suspect.user_id
            for tile in report.tiles
            if corporation_id in (None, tile.id)
            for suspect in _accounts(tile)
        }
    )


def _accounts(tile) -> list:
    """The marked accounts a Corporation page shows: its mains' and its visitors'."""
    return [*tile.suspects, *(visitor.suspect for visitor in tile.visitors)]


def _victim_mains(victim_ids) -> dict:
    """Victim character ID -> the ID of its account's main, for the audit link; a victim without an account is left out.

    Read at every view, not stored: an alt can change hands without a recalculation.
    """
    return dict(
        CharacterOwnership.objects.filter(
            character__character_id__in=victim_ids, user__profile__main_character__isnull=False
        ).values_list("character__character_id", "user__profile__main_character__character_id")
    )


def _kill_rows(config) -> list:
    """Every stored blue kill of the configured Alliance, one row per main and killmail, the latest first."""
    if not config.alliance:
        return []
    kills = list(
        worth_counting(BlueKill.objects.filter(alliance_id=config.alliance.alliance_id), config)
        .select_related("reviewed_by__profile__main_character")
        .order_by("-time", "killmail_id", "character_id")
    )
    character_ids = {kill.character_id for kill in kills}
    names = dict(
        EveCharacter.objects.filter(character_id__in=character_ids).values_list("character_id", "character_name")
    )
    victim_ids = {kill.victim_id for kill in kills if kill.victim_id}
    owners = dict(
        CharacterOwnership.objects.filter(character__character_id__in=character_ids | victim_ids).values_list(
            "character__character_id", "user_id"
        )
    )
    groups = {}
    # a copy made before own kills were left out
    for kill in (kill for kill in kills if not own_kill(owners, kill.character_id, kill.victim_id)):
        # a character nobody owns stands alone
        owner = owners.get(kill.character_id, ("character", kill.character_id))
        groups.setdefault((kill.killmail_id, owner), []).append(kill)
    mains = _victim_mains(victim_ids)
    rows = []
    for group in groups.values():
        row = group[0]
        row.named_characters = [
            (kill.character_id, names.get(kill.character_id) or str(kill.character_id)) for kill in group
        ]
        row.character = ", ".join(name for _character_id, name in row.named_characters)
        row.victim_main_id = mains.get(row.victim_id)
        row.million = million(row.value)
        # kill_note writes the group at once; a row reviewed alone before keeps the group open
        row.cleared = all(kill.cleared for kill in group)
        row.note = next((kill.note for kill in group if kill.note), "")
        latest = max((kill for kill in group if kill.reviewed_at), key=lambda kill: kill.reviewed_at, default=None)
        row.reviewed_at = latest.reviewed_at if latest else None
        row.reviewed_by = latest.reviewed_by if latest else None
        rows.append(row)
    return rows


def _finding_rows(config, kind) -> list:
    """Every finding of a reviewed marker (contacts, ISK, contracts) in the stored result, the cleared ones too,
    with the main and who changed it last: a contact per main and standing, ISK and contracts per case."""
    current = _snapshot(config)
    if current is None:
        return []
    reviews = {
        (review.main_id, review.key): review
        for review in FindingReview.objects.filter(
            alliance_id=config.alliance.alliance_id, kind=kind
        ).select_related("reviewed_by__profile__main_character")
    }
    findings = {
        (kind, main_id, key): (review.cleared, review.note, review.items) for (main_id, key), review in reviews.items()
    }
    cases = snapshots.contact_rows if kind == CONTACTS else snapshots.case_rows
    rows = []
    # a visitor whose main is in the Alliance is a suspect of its main's Corporation as well: list it once
    seen = set()
    for corporation in current.data["corporations"]:
        for suspect in [*corporation["suspects"], *corporation.get("visitors", [])]:
            if suspect["main_id"] in seen:
                continue
            seen.add(suspect["main_id"])
            for marker in (marker for marker in suspect["markers"] if marker["kind"] == kind):
                for row in cases(marker, suspect["main_id"], findings):
                    if "key" not in row:
                        # a snapshot older than the reviews of this marker: nothing to tick until the next run
                        continue
                    review = reviews.get((suspect["main_id"], row["key"]))
                    rows.append(
                        {
                            **row,
                            "main_id": suspect["main_id"],
                            "main_name": suspect["main_name"],
                            "reviewed_at": review.reviewed_at if review else None,
                            "reviewed_by": review.reviewed_by if review else None,
                        }
                    )
    return rows


def _log_rows(config, finding_rows: dict) -> list:
    """Every saved note and tick of the configured Alliance, the latest first."""
    if not config.alliance:
        return []
    entries = list(
        ReviewLog.objects.filter(alliance_id=config.alliance.alliance_id)
        .select_related("changed_by__profile__main_character")
        .order_by("-changed_at", "-id")
    )
    kill_characters = {entry.character_id for entry in entries if entry.kind == BLUE_KILLS}
    # read now, as the victims' mains: an entry keeps the character its kill was saved for
    mains = _victim_mains(kill_characters)
    names = dict(
        EveCharacter.objects.filter(
            character_id__in={entry.character_id for entry in entries} | set(mains.values())
        ).values_list("character_id", "character_name")
    )
    # read now, like the mains: whose account each entry's character belongs to
    owners = dict(
        CharacterOwnership.objects.filter(
            character__character_id__in={entry.character_id for entry in entries}
        ).values_list("character__character_id", "user_id")
    )
    victims = dict(
        BlueKill.objects.filter(
            alliance_id=config.alliance.alliance_id,
            killmail_id__in=[int(entry.key) for entry in entries if entry.kind == BLUE_KILLS],
        ).values_list("killmail_id", "victim")
    )
    # a finding gone from the last calculation keeps its key: "<contact ID>:<standing>" or
    # "<character ID>:<counterpart ID>:<case>"
    def finding(kind, row):
        if kind == CONTACTS:
            return row["contact"]
        if kind == MEMBERSHIP:
            return row["group"]
        if kind == CORP_CHANGES:
            return f"{row['character']}: {row['count']}"
        if kind == OWNER_CHANGES:
            # the earlier owners, as the cleared findings of the Corporation page name them
            return f"{row['character']}: {', '.join(sorted({item[2] for item in row['items']}, key=str.lower))}"
        return f"{row['character']} – {row['counterpart']}"

    findings_by_key = {
        (kind, row["main_id"], row["key"]): finding(kind, row) for kind, rows in finding_rows.items() for row in rows
    }
    for entry in entries:
        entry.label = LABELS.get(entry.kind, entry.kind)
        if entry.kind == IGNORED_COUNTERPARTS:
            # a counterpart, not a finding of a main: no main to name, the key holds its name
            entry.label = _("Ignored counterpart")
            entry.main_id = None
            entry.main_name = ""
            entry.finding = entry.key
            entry.own_account = False
            continue
        if entry.kind == BLUE_KILLS:
            entry.main_id = mains.get(entry.character_id, entry.character_id)
            entry.killmail_id = int(entry.key)
            entry.finding = victims.get(entry.killmail_id) or entry.key
        else:
            entry.main_id = entry.character_id
            entry.finding = findings_by_key.get((entry.kind, entry.character_id, entry.key), entry.key)
        entry.main_name = names.get(entry.main_id) or str(entry.main_id)
        # the reviewer's own account: allowed (user, 2026-11-12), but the reader should see it at a glance
        # shortcut: ownership of today, not of the save; store it on ReviewLog if characters change hands often
        entry.own_account = entry.changed_by_id is not None and owners.get(entry.character_id) == entry.changed_by_id
    return entries


@any_permission_required(VIEW_SUSPECTS)
@require_POST
def kill_note(request):
    """Stores the note and the cleared tick of one killmail for every character of the posted one's main."""
    config = SpyConfiguration.get_solo()
    try:
        character_id = int(request.POST.get("character_id", ""))
        killmail_id = int(request.POST.get("killmail_id", ""))
    except ValueError:
        return HttpResponseBadRequest("character_id and killmail_id must be numbers")
    text, cleared, refused = _posted_note(request)
    if refused:
        return refused
    # the user's rule: one tick per main and killmail, however many of its characters were on it
    owner = CharacterOwnership.objects.filter(character__character_id=character_id).values_list("user_id", flat=True)
    characters = CharacterOwnership.objects.filter(user_id__in=owner).values_list("character__character_id", flat=True)
    # only a kill of the configured Alliance: the pages show no other
    group = BlueKill.objects.filter(
        alliance_id=config.alliance.alliance_id if config.alliance else None,
        killmail_id=killmail_id,
        character_id__in=[character_id, *characters],
    )
    with transaction.atomic():
        # the group's state as _kill_rows shows it: cleared only when every row is
        previous = list(group.select_for_update().values_list("cleared", "note"))
        if not previous:
            raise Http404
        now = timezone.now()
        group.update(note=text, cleared=cleared, reviewed_at=now, reviewed_by=request.user)
        ReviewLog.objects.create(
            alliance_id=config.alliance.alliance_id,
            kind=BLUE_KILLS,
            character_id=character_id,
            key=str(killmail_id),
            cleared=cleared,
            note=text,
            previous_cleared=all(was_cleared for was_cleared, _note in previous),
            previous_note=next((note for _cleared, note in previous if note), ""),
            changed_at=now,
            changed_by=request.user,
        )
    return JsonResponse({"note": text, "cleared": cleared})


@any_permission_required(VIEW_SUSPECTS)
@require_POST
def kill_day_note(request):
    """Stores one note and tick on every open blue kill of a main on one date, as the Corporation page groups them."""
    config = SpyConfiguration.get_solo()
    try:
        main_id = int(request.POST.get("main_id", ""))
        day = date.fromisoformat(request.POST.get("date", "")).isoformat()
    except ValueError:
        return HttpResponseBadRequest("main_id must be a number and date a date")
    text, cleared, refused = _posted_note(request)
    if refused:
        return refused
    report = _report(config)
    # only the kills the page shows, and of them only the open ones (user, 2026-11-13): a cleared one keeps its note
    rows = [
        row
        for tile in (report.tiles if report else [])
        for suspect in tile.suspects
        if suspect.main.character_id == main_id and BLUE_KILLS in suspect.markers
        for row in suspect.markers[BLUE_KILLS].rows
        if row["date"] == day and not row["cleared"]
    ]
    if not rows:
        raise Http404
    stored = 0
    with transaction.atomic():
        now = timezone.now()
        for row in rows:
            group = BlueKill.objects.filter(
                alliance_id=config.alliance.alliance_id,
                killmail_id=row["killmail_id"],
                character_id__in=row["character_ids"],
            )
            previous = list(group.select_for_update().values_list("cleared", "note"))
            # cleared by someone else since the snapshot was read: theirs stays
            if not previous or all(was_cleared for was_cleared, _note in previous):
                continue
            group.update(note=text, cleared=cleared, reviewed_at=now, reviewed_by=request.user)
            ReviewLog.objects.create(
                alliance_id=config.alliance.alliance_id,
                kind=BLUE_KILLS,
                character_id=row["character_ids"][0],
                key=str(row["killmail_id"]),
                cleared=cleared,
                note=text,
                previous_cleared=False,
                previous_note=next((note for _cleared, note in previous if note), ""),
                changed_at=now,
                changed_by=request.user,
            )
            stored += 1
    return JsonResponse({"note": text, "cleared": cleared, "count": stored})


def _posted_note(request) -> tuple:
    """(note, cleared, None) as posted, or a refusal in the last place."""
    text = " ".join(request.POST.get("note", "").split())
    if len(text) > KILL_NOTE_LENGTH:
        return "", False, HttpResponseBadRequest("note too long")
    cleared = request.POST.get("cleared") == "1"
    # the user's rule: whoever clears a finding says why, or the next reader cannot tell what was checked -
    # except an admin, who ticks findings off in the settings tabs (user, 2026-11-09); the Corporation page
    # still asks every viewer for a note, but only in its popup
    if cleared and not text and not request.user.has_perm(MANAGE_SETTINGS):
        return "", False, HttpResponseBadRequest("a cleared finding needs a note")
    return text, cleared, None


# the markers whose findings take a note and a tick here; blue kills have kill_note
REVIEWED_KINDS = (MEMBERSHIP, CORP_CHANGES, OWNER_CHANGES, CONTACTS, MAILS, WALLET, CONTRACTS)


@any_permission_required(VIEW_SUSPECTS)
@require_POST
def finding_note(request):
    """Stores the note and the cleared tick of one finding of a main (``key``), or of every open case of ISK or
    contracts whose last interaction was on one ``date``, as the Corporation page groups them."""
    config = SpyConfiguration.get_solo()
    if not config.alliance:
        raise Http404
    kind = request.POST.get("kind", "")
    key = request.POST.get("key", "")
    if kind not in REVIEWED_KINDS or len(key) > FindingReview._meta.get_field("key").max_length:
        return HttpResponseBadRequest("unknown finding")
    try:
        main_id = int(request.POST.get("main_id", ""))
        day = date.fromisoformat(request.POST["date"]).isoformat() if not key else ""
    except (KeyError, ValueError):
        return HttpResponseBadRequest("main_id must be a number, and a key or a date given")
    rows = [row for row in _finding_rows(config, kind) if row["main_id"] == main_id]
    # only a finding the pages show: a review ahead of its finding would clear it unseen; of a day only the
    # open ones (user, 2026-11-13): a cleared one keeps its note
    rows = [row for row in rows if row["key"] == key] if key else [
        row for row in rows if row.get("last") == day and not row["cleared"]
    ]
    if not rows:
        raise Http404
    text, cleared, refused = _posted_note(request)
    if refused:
        return refused
    stored = 0
    with transaction.atomic():
        now = timezone.now()
        for row in rows:
            finding = {"alliance_id": config.alliance.alliance_id, "kind": kind, "key": row["key"]}
            previous = FindingReview.objects.select_for_update().filter(main_id=main_id, **finding).first()
            if day and previous and previous.cleared:
                # cleared by someone else since the page was read: theirs stays
                continue
            items = previous.items if previous else []
            if cleared and not items:
                # the first tick fixes the case: what it holds now stays its own, anything later is a new case
                items = [item[0] for item in row.get("items", [])]
            FindingReview.objects.update_or_create(
                main_id=main_id,
                **finding,
                defaults={
                    "note": text, "cleared": cleared, "reviewed_at": now, "reviewed_by": request.user, "items": items,
                },
            )
            ReviewLog.objects.create(
                character_id=main_id,
                **finding,
                cleared=cleared,
                note=text,
                previous_cleared=previous.cleared if previous else None,
                previous_note=previous.note if previous else "",
                changed_at=now,
                changed_by=request.user,
            )
            stored += 1
    return JsonResponse({"note": text, "cleared": cleared, **({"count": stored} if day else {})})


def _killmails_missing(config) -> str:
    """Why the blue kills cannot be found, for the notice above the marker pages; empty when they can."""
    if BLUE_KILLS in (config.disabled_markers or ()):
        return ""
    if not killmails.is_installed():
        return "not_installed"
    if not killmails.is_storing():
        return "not_storing"
    return ""


def _switched_off(config) -> list:
    """The labels of the markers the pages leave out, for the notice above them."""
    disabled = config.disabled_markers or ()
    return [LABELS[kind] for kind in KINDS if kind in disabled]


@any_permission_required(VIEW_SUSPECTS)
def corporations(request):
    started = time.perf_counter()
    config = SpyConfiguration.get_solo()
    report = _report(config)
    return _render(
        request,
        "eos_spy_network/corporations.html",
        {
            **_notices(config),
            "report": report,
            "tiles": report.tiles if report else [],
            "switched_off": _switched_off(config),
            "killmails_missing": _killmails_missing(config),
        },
        NAV_MARKERS,
        started,
    )


@any_permission_required(VIEW_SUSPECTS, VIEW_OWN_CORPORATION)
def corporation(request, corporation_id):
    started = time.perf_counter()
    if not sees_corporation(request.user, corporation_id):
        raise Http404
    config = SpyConfiguration.get_solo()
    report = _report(config)
    # a Corporation outside the configured Alliance has no page
    tile = report.tile(corporation_id) if report else None
    if tile is None:
        raise Http404
    kill_rows = [
        row for suspect in _accounts(tile) if BLUE_KILLS in suspect.markers for row in suspect.markers[BLUE_KILLS].rows
    ]
    # a snapshot of 0.0.17 or older has no victim IDs until the next run
    mains = _victim_mains({row["victim_id"] for row in kill_rows if row.get("victim_id")})
    for row in kill_rows:
        row["victim_main_id"] = mains.get(row.get("victim_id"))
    return _render(
        request,
        "eos_spy_network/corporation.html",
        {
            **_notices(config),
            "report": report,
            "tile": tile,
            "note_length": KILL_NOTE_LENGTH,
            "note_presets": config.note_presets,
            "switched_off": _switched_off(config),
            "killmails_missing": _killmails_missing(config),
        },
        NAV_MARKERS,
        started,
    )


@any_permission_required(VIEW_SUSPECTS)
def network(request):
    started = time.perf_counter()
    config = SpyConfiguration.get_solo()
    report = _report(config)
    return _render(
        request,
        "eos_spy_network/network.html",
        {
            **_notices(config),
            "report": report,
            "tiles": report.network_tiles if report else [],
            "highlights": report.highlight_tiles(config.highlight_counterparts or {}) if report else [],
            "suggestions": report.suggestions() if report else [],
        },
        NAV_NETWORK,
        started,
    )


@any_permission_required(VIEW_SUSPECTS)
def network_search(request):
    started = time.perf_counter()
    config = SpyConfiguration.get_solo()
    report = _report(config)
    query = request.GET.get("q", "").strip()
    # a highlight tile's link names its party by ID too; the box below keeps only the name
    raw_id = request.GET.get("id", "")
    eve_id = int(raw_id) if raw_id.isdigit() else None
    suggestions = report.suggestions() if report else []
    rows = []
    if report and (query or eve_id is not None):
        # the rows carry the age, so the birthdays come first; one query over every account the search reads
        fill_birthdays(account for tile in report.network_tiles for account in tile.accounts)
        rows = report.search(query, eve_id)
    return _render(
        request,
        "eos_spy_network/network_search.html",
        {
            **_notices(config),
            "report": report,
            "query": query,
            "suggestions": suggestions,
            # a typed text no party carries is added as an option, or the box would come back empty
            "query_listed": any(query in names for _label, names in suggestions),
            "rows": rows,
        },
        NAV_NETWORK,
        started,
    )


@any_permission_required(VIEW_SUSPECTS)
def network_corporation(request, corporation_id):
    started = time.perf_counter()
    config = SpyConfiguration.get_solo()
    report = _report(config)
    tile = report.network_tile(corporation_id) if report else None
    if tile is None:
        raise Http404
    fill_birthdays(tile.accounts)
    return _render(
        request,
        "eos_spy_network/network_corporation.html",
        {**_notices(config), "report": report, "tile": tile, "note_length": KILL_NOTE_LENGTH},
        NAV_NETWORK,
        started,
    )


@any_permission_required(VIEW_SUSPECTS, VIEW_OWN_CORPORATION)
def contracts(request, character_id, counterpart_id):
    """The popup of a contract payment: the contracts of one own character with one counterpart, as HTML."""
    if not corptools_installed():
        raise Http404
    config = SpyConfiguration.get_solo()
    report = _report(config)
    # only a pair the ISK marker offers the button for: any other character's contracts are not ours to show
    offered = report is not None and any(
        (row.get("character_id"), row.get("counterpart_id")) == (character_id, counterpart_id)
        and row.get("contract_payments")
        for tile in report.tiles
        if sees_corporation(request.user, tile.id)
        for suspect in _accounts(tile)
        if WALLET in suspect.markers
        for row in suspect.markers[WALLET].rows
    )
    if not offered:
        raise Http404
    return render(
        request,
        "eos_spy_network/partials/contract-details.html",
        {
            "contracts": contract_details.details(
                character_id, counterpart_id, config.since(), config.ignored_ref_types or ()
            )
        },
    )


@any_permission_required(VIEW_SUSPECTS)
def network_contracts(request, character_id, counterpart_id):
    """The popup of a Network link's private contracts: one own character with one counterpart, as HTML."""
    if not corptools_installed():
        raise Http404
    config = SpyConfiguration.get_solo()
    report = _report(config)
    # only a pair the Network shows with contracts: any other character's contracts are not ours to show
    offered = report is not None and any(
        (link.character_id, link.counterpart_id) == (character_id, counterpart_id) and link.contracts
        for tile in report.network_tiles
        for account in tile.accounts
        for link in account.links
    )
    if not offered:
        raise Http404
    return render(
        request,
        "eos_spy_network/partials/contract-details.html",
        {"contracts": contract_details.private(character_id, counterpart_id, config.since())},
    )


@any_permission_required(VIEW_SUSPECTS)
def network_payment_contracts(request, character_id, counterpart_id):
    """The popup of a Network link's contract payments: the contracts without items behind them, as HTML."""
    if not corptools_installed():
        raise Http404
    config = SpyConfiguration.get_solo()
    report = _report(config)
    # only a pair the Network shows with contract payments: any other character's contracts are not ours to show
    offered = report is not None and any(
        (link.character_id, link.counterpart_id) == (character_id, counterpart_id) and link.contract_payments
        for tile in report.network_tiles
        for account in tile.accounts
        for link in account.links
    )
    if not offered:
        raise Http404
    return render(
        request,
        "eos_spy_network/partials/contract-details.html",
        {
            "contracts": contract_details.payments(
                character_id, counterpart_id, config.since(), config.ignored_ref_types or ()
            )
        },
    )


@any_permission_required(VIEW_SUSPECTS, VIEW_OWN_CORPORATION)
def capital_contract(request, contract_id):
    """The popup of one contract of the capital marker, as HTML."""
    report = _report(SpyConfiguration.get_solo())
    # only a contract the marker lists on a tile the viewer sees: any other contract is not ours to show
    offered = report is not None and next(
        (
            row
            for tile in report.tiles
            if sees_corporation(request.user, tile.id)
            for suspect in _accounts(tile)
            if CAPITAL_CONTRACTS in suspect.markers
            for row in suspect.markers[CAPITAL_CONTRACTS].rows
            if row.get("contract_id") == contract_id
        ),
        None,
    )
    if not offered:
        raise Http404
    return render(
        request,
        "eos_spy_network/partials/contract-details.html",
        {"contracts": contract_details.contract(contract_id), "ingame_ships": offered["ships"]},
    )


def _start_rebuild() -> bool:
    """Queue the task; False when the broker cannot take it."""
    progress.queued()
    try:
        update_snapshot.delay()
    except OperationalError:
        # Redis or the broker is down; a 500 would hide what else the request did
        progress.finished()
        return False
    return True


@any_permission_required(VIEW_SUSPECTS)
@require_POST
def rebuild(request):
    if _start_rebuild():
        messages.info(request, _("The markers and connections are being recalculated."))
    else:
        messages.error(request, _("The recalculation could not be started: the task queue is not reachable."))
    return redirect(_own_page(request) or "eos_spy_network:index")


def _own_page(request) -> str:
    """The posted ``next`` when it is a page of this site, the page a button was on; else an empty string."""
    target = request.POST.get("next", "")
    # a path only: redirect() would look a bare word up as a URL name and fail on an unknown one
    if not target.startswith("/") or not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}):
        return ""
    return target


def _counterpart_name(report, counterpart_id: int) -> str | None:
    """The stored name of a counterpart the Network or the markers ISK and Contracts list; None for any other."""
    if report is None:
        return None
    for tile in report.network_tiles:
        for account in tile.accounts:
            if counterpart_id in account.counterparts:
                return account.counterparts[counterpart_id]
    for tile in report.tiles:
        for suspect in _accounts(tile):
            for kind in (WALLET, CONTRACTS):
                for row in suspect.markers[kind].rows if kind in suspect.markers else ():
                    if row.get("counterpart_id") == counterpart_id:
                        return row["counterpart"]
    return None


def _log_ignored(config, counterpart_id: int, name: str, ignored: bool, reason: str, previous: str, user) -> None:
    """One line on the log page: ignored with its reason, or taken back with the reason it had."""
    ReviewLog.objects.create(
        alliance_id=config.alliance.alliance_id,
        kind=IGNORED_COUNTERPARTS,
        character_id=counterpart_id,
        key=name[:64],
        cleared=ignored,
        note=reason,
        previous_cleared=not ignored,
        previous_note=previous,
        changed_at=timezone.now(),
        changed_by=user,
    )


@all_permissions_required(MANAGE_SETTINGS, VIEW_SUSPECTS)
@require_POST
def ignore_counterpart(request):
    """The button of the Network and the ISK and contract tables: leave one counterpart out, then recalculate."""
    config = SpyConfiguration.get_solo()
    try:
        counterpart_id = int(request.POST.get("counterpart_id", ""))
    except ValueError:
        return HttpResponseBadRequest()
    # the user's rule: whoever ignores a counterpart says why, as the log and the settings list show it
    reason = " ".join(request.POST.get("reason", "").split())
    if not reason or len(reason) > KILL_NOTE_LENGTH:
        return HttpResponseBadRequest("a reason of at most %d characters is needed" % KILL_NOTE_LENGTH)
    # only a counterpart a page lists, and its name is the stored one, not the posted one
    name = _counterpart_name(_report(config), counterpart_id)
    if name is None:
        raise Http404
    main = request.user.profile.main_character
    entry = {
        "name": name,
        "reason": reason,
        "by": main.character_name if main else request.user.username,
        "at": timezone.localdate().isoformat(),
    }
    config.ignored_network_counterparts = {**(config.ignored_network_counterparts or {}), str(counterpart_id): entry}
    config.save(update_fields=["ignored_network_counterparts"])
    _log_ignored(config, counterpart_id, name, True, reason, "", request.user)
    if _start_rebuild():
        messages.success(
            request, _("%(name)s is ignored. The markers and connections are being recalculated.") % {"name": name}
        )
    else:
        messages.warning(
            request,
            _("%(name)s is ignored, but the task queue is not reachable: recalculate once it is back.")
            % {"name": name},
        )
    # the page the button was on; the Network passes its overview, as a Corporation's Network page is a 404 once
    # its last connection is gone
    return redirect(_own_page(request) or "eos_spy_network:network")


# the CEO's Corporation page shows the bar too, without the button that starts a run
@any_permission_required(VIEW_SUSPECTS, VIEW_OWN_CORPORATION)
def rebuild_progress(request):
    """The running step for progress.js; ``running`` false once the task is done."""
    state = progress.current()
    return JsonResponse({"running": state is not None, **(state or {})})


@any_permission_required(MANAGE_SETTINGS)
def settings(request):
    config = SpyConfiguration.get_solo()
    # read before is_valid(): validating already writes the posted values into the instance
    before = dict(config.ignored_network_counterparts or {})
    form = SpyConfigurationForm(request.POST or None, instance=config)
    rows = source_rows(config)
    tab = request.GET.get("tab")

    if request.method == "POST" and form.is_valid():
        form.save()
        if config.alliance:
            for eve_id, entry in before.items():
                if eve_id not in config.ignored_network_counterparts:
                    _log_ignored(config, int(eve_id), entry["name"], False, "", entry["reason"], request.user)
        # the ticks belong to the table the viewer saw: the Alliance before this save
        save_sources(rows, request.POST.getlist("source"))
        if _start_rebuild():
            messages.success(request, _("Settings saved. The markers and connections are being recalculated."))
        else:
            messages.warning(
                request,
                _("Settings saved, but the task queue is not reachable: recalculate once it is back."),
            )
        # back to the tab whose Save button was pressed
        tab = request.POST.get("tab")
        target = reverse("eos_spy_network:settings")
        return redirect(f"{target}?tab={tab}" if tab in SETTINGS_TABS[1:] else target)

    if form.errors:
        # the tab with the error, or it hides behind another
        tab = TAB_MARKERS if set(form.errors) == {"markers"} else TAB_ALLIANCE
    # the findings are suspicion data: manage_settings alone does not open them
    reviewer = request.user.has_perm(VIEW_SUSPECTS)
    tabs = SETTINGS_TABS if reviewer else SETTINGS_TABS[:3]
    return _render(
        request,
        "eos_spy_network/settings.html",
        {
            "form": form,
            # the tab titles: the markers' own names, not a copy that could drift
            "labels": LABELS,
            "rows": rows,
            "kills": _kill_rows(config) if reviewer else [],
            "contacts": _finding_rows(config, CONTACTS) if reviewer else [],
            "membership_rows": _finding_rows(config, MEMBERSHIP) if reviewer else [],
            "join_rows": _finding_rows(config, CORP_CHANGES) if reviewer else [],
            "owner_rows": _finding_rows(config, OWNER_CHANGES) if reviewer else [],
            "mail_rows": _finding_rows(config, MAILS) if reviewer else [],
            "wallet_rows": _finding_rows(config, WALLET) if reviewer else [],
            "contract_rows": _finding_rows(config, CONTRACTS) if reviewer else [],
            "note_length": KILL_NOTE_LENGTH,
            "note_presets": config.note_presets,
            "tab": tab if tab in tabs else TAB_ALLIANCE,
        },
        NAV_SETTINGS,
    )


# the log names the reviewed mains and findings: suspicion data, as the review tabs of the settings
@all_permissions_required(MANAGE_SETTINGS, VIEW_SUSPECTS)
def log(request):
    config = SpyConfiguration.get_solo()
    findings = {kind: _finding_rows(config, kind) for kind in REVIEWED_KINDS}
    return _render(request, "eos_spy_network/log.html", {"log": _log_rows(config, findings)}, NAV_LOG)


@all_permissions_required(MANAGE_SETTINGS, VIEW_SUSPECTS)
def statistics(request):
    stats = SweepStats.objects.first()
    context = {"stats": stats}
    if stats:
        names = {
            str(corporation_id): (name, ticker)
            for corporation_id, name, ticker in EveCorporationInfo.objects.filter(
                corporation_id__in=[int(key) for key in stats.per_corporation]
            ).values_list("corporation_id", "corporation_name", "corporation_ticker")
        }
        context["regions"] = sorted(stats.per_region.items(), key=lambda item: (-item[1], item[0]))
        # a Corporation that left Auth since the sweep keeps its ID
        context["corporations"] = sorted(
            ((key, *names.get(key, (key, "")), count) for key, count in stats.per_corporation.items()),
            key=lambda row: (-row[3], row[1]),
        )
    return _render(request, "eos_spy_network/statistics.html", context, NAV_STATISTICS)
