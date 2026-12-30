import pandas as pd
import requests
import os
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from collections import Counter

# Configuration
DATA_SOURCES = {
    '2022': 'https://storage.data.gov.my/transportation/cars_2022.parquet',
    '2023': 'https://storage.data.gov.my/transportation/cars_2023.parquet',
    '2024': 'https://storage.data.gov.my/transportation/cars_2024.parquet',
    '2025': 'https://storage.data.gov.my/transportation/cars_2025.parquet',
    '2026': 'https://storage.data.gov.my/transportation/cars_2026.parquet',
    'fuel_types': 'https://storage.data.gov.my/transportation/registrations_type_fuel.parquet'
}

OUTPUT_DIR = Path(os.environ.get('EV_OUTPUT_DIR') or (Path(__file__).parent.parent / 'public' / 'data'))
CACHE_DIR = Path(__file__).parent / 'ocm_cache'


def _env_flag(name, default=True):
    """Read a boolean-ish environment variable.

    An unset OR empty value falls back to the default: GitHub Actions renders a
    missing workflow_dispatch input as an empty string, which must not silently
    disable the refresh.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# --- Pipeline policy -----------------------------------------------------------
# FORCE_REFRESH: always attempt to re-download the upstream DOSM datasets instead
# of trusting the parquet files committed to this repository. Without this the
# monthly job only ever re-aggregated the frozen 2026-05-20 snapshot.
FORCE_REFRESH = _env_flag('FORCE_REFRESH', True)
# ALLOW_STALE_FALLBACK: when a refresh was requested but upstream is unreachable,
# fall back to the committed snapshot instead of failing. Default is OFF: silently
# re-publishing a frozen snapshot is the exact defect that ran for seven months, so
# the pipeline must go red unless an operator deliberately accepts stale data.
ALLOW_STALE_FALLBACK = _env_flag('ALLOW_STALE_FALLBACK', False)
# Datasets whose newest row is older than this are considered broken upstream.
MAX_STALE_DAYS = _env_int('MAX_STALE_DAYS', 120)
# registrations_type_fuel.parquet is an aggregate series that DOSM republishes on a
# laggier cadence than the per-registration microdata. Judging it against the same
# budget would turn a legitimate publication lag into a red monthly build.
FUEL_TYPES_MAX_STALE_DAYS = _env_int('FUEL_TYPES_MAX_STALE_DAYS', 400)
# Reject a refresh that loses more than this share of previously loaded rows
# (guards against a truncated/partial upstream file overwriting good data).
ROW_DROP_TOLERANCE = _env_int('ROW_DROP_TOLERANCE_PCT', 20)
# HTTP timeouts for the fsspec reader, so a stalled socket becomes a retryable
# failure instead of burning the whole CI budget.
UPSTREAM_TIMEOUT = _env_int('UPSTREAM_TIMEOUT', 60)
UPSTREAM_CONNECT_TIMEOUT = _env_int('UPSTREAM_CONNECT_TIMEOUT', 15)
UPSTREAM_ATTEMPTS = _env_int('UPSTREAM_ATTEMPTS', 3)
# Abort the OCM loop once this many downloads fail in a row (throttling detector).
OCM_CONSECUTIVE_FAILURE_LIMIT = _env_int('OCM_CONSECUTIVE_FAILURE_LIMIT', 25)
# Abort if more than this share of OCM POI files fails to download.
OCM_MAX_FAILURE_PCT = _env_int('OCM_MAX_FAILURE_PCT', 10)
# ALLOW_PARTIAL opts in to publishing with synthetic/emergency charging numbers.
# Off by default: fabricated KPIs must never be committed silently.
ALLOW_PARTIAL = _env_flag('ALLOW_PARTIAL', False)
# Re-download every OCM POI file even when a cached copy exists, so edited stations
# are picked up. Falls back to cache-first when an operator turns this off.
OCM_FULL_REFETCH = _env_flag('OCM_FULL_REFETCH', True)

# Derive the car-year window from DATA_SOURCES so a future year cannot be loaded
# and then silently dropped by a hardcoded list further down the pipeline.
CAR_YEARS = [k for k in DATA_SOURCES if k != 'fuel_types']

# Last-resort charging totals, previously used as an implicit silent fallback. They
# are only reachable when an operator sets ALLOW_PARTIAL=1, and are labelled as
# synthetic in pipeline_health so the dashboard never presents them as live data.
EMERGENCY_OCM_FALLBACK = {
    'total_stations': 818,
    'total_bays': 2504,
    'total_ac': 1382,
    'total_dc': 1082,
    'corridors': [],
    'state_chargers': {},
    'top_cpos': [],
    'netr_target': 10000,
    'netr_progress': 25.0,
}


class PipelineError(RuntimeError):
    """A fatal data-quality problem. Surfaces as a non-zero CI exit code."""


RUN_HEALTH = {
    'started_utc': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
    'force_refresh': FORCE_REFRESH,
    'datasets': {},
    'charging': {},
    'warnings': [],
    'errors': [],
}


def add_warning(msg):
    print(f"  WARNING: {msg}")
    RUN_HEALTH['warnings'].append(msg)


def atomic_write_parquet(df, dest):
    """Never leave a half-written parquet behind if the process dies mid-write."""
    dest = Path(dest)
    tmp = Path(str(dest) + '.tmp')
    df.to_parquet(tmp, engine='pyarrow', compression='snappy', index=False)
    os.replace(tmp, dest)


def _persist_schema_contract(dest):
    """Column contract of an already-published parquet, read from metadata only."""
    if not Path(dest).exists():
        return None
    try:
        import pyarrow.parquet as pq
        return list(pq.read_schema(dest).names)
    except Exception:
        return list(pd.read_parquet(dest, columns=[]).columns)


def _assert_persist_schema(frame, dest):
    """The dashboard reads these parquet files directly, so their shape is an API.

    A sync job may refresh values but must never add, drop or rename columns; that
    has to be a deliberate frontend change. Column ORDER is not part of the contract -
    upstream may reshuffle harmless column order - so it is normalised instead of
    failing the run. Returns the published column order, or None if unpublished.
    """
    expected = _persist_schema_contract(dest)
    if expected is None:
        return None
    actual = set(frame.columns)
    if actual != set(expected):
        raise PipelineError(
            f"{Path(dest).name}: refreshed schema differs from the published file "
            f"(added {sorted(actual - set(expected))}, "
            f"removed {sorted(set(expected) - actual)})."
        )
    return expected


def fetch_upstream_parquet(url):
    """Download a DOSM parquet with bounded timeouts and retries.

    A single transient 5xx or socket stall previously aborted the whole dataset.
    """
    last_exc = None
    for attempt in range(UPSTREAM_ATTEMPTS):
        try:
            return pd.read_parquet(
                url,
                storage_options={'timeout': UPSTREAM_TIMEOUT, 'connect_timeout': UPSTREAM_CONNECT_TIMEOUT},
            )
        except Exception as exc:
            last_exc = exc
            if attempt < UPSTREAM_ATTEMPTS - 1:
                time.sleep(2 * (attempt + 1))
    raise last_exc


# --- Open Charge Map reference IDs --------------------------------------------
# Verified against the Malaysian POI export cached in data_pipeline/ocm_cache:
# CurrentTypeID 30 aligns with LevelID 3 (fast, 50-400kW, up to 1000V) and
# CurrentTypeID 10/20 align with LevelID 2 (3.7-22kW), i.e. 30 = DC, 10/20 = AC.
OCM_CURRENT_TYPE_AC = {10, 20}
OCM_CURRENT_TYPE_DC = {30}
# Connector IDs that physically cannot emit the other current kind. 18 = CCS
# Combo 1, 26 = GB/T DC, 33 = CHAdeMO, 1/3/11/12/25/34 = AC-only connectors.
# Tesla/NASVE (2) and CCS Combo 2 (1036) support both kinds, so they are left
# ambiguous here and defer to the contributor-entered CurrentTypeID.
OCM_CONNECTOR_DC_ONLY = {18, 26, 33}
OCM_CONNECTOR_AC_ONLY = {1, 3, 11, 12, 25, 34}
OCM_LEVEL_FAST = 3
OCM_DC_POWER_KW = 50
OCM_AC_POWER_KW = 22


def _title_of(value):
    """Read .Title from an embedded reference object, tolerating plain strings."""
    if isinstance(value, dict):
        return str(value.get('Title', ''))
    return str(value) if value else ''


def classify_connector(conn):
    """Return ('ac'|'dc', reason) for one OCM connection record.

    Priority: physically-exclusive connector -> explicit CurrentTypeID ->
    legacy embedded titles -> charging level -> power rating.
    """
    ctype_id = conn.get('ConnectionTypeID')
    current_id = conn.get('CurrentTypeID')
    power = conn.get('PowerKW') or 0
    level = conn.get('LevelID')

    if ctype_id in OCM_CONNECTOR_DC_ONLY:
        return 'dc', 'connector_dc_only'
    if ctype_id in OCM_CONNECTOR_AC_ONLY:
        return 'ac', 'connector_ac_only'
    if current_id in OCM_CURRENT_TYPE_DC:
        return 'dc', 'current_type_dc'
    if current_id in OCM_CURRENT_TYPE_AC:
        return 'ac', 'current_type_ac'

    legacy = f"{_title_of(conn.get('ConnectionType'))} {_title_of(conn.get('CurrentType'))}".lower()
    if any(k in legacy for k in ('dc', 'chademo', 'ccs', 'combo')):
        return 'dc', 'legacy_title'
    if 'ac' in legacy:
        return 'ac', 'legacy_title'

    if level == OCM_LEVEL_FAST:
        return 'dc', 'level_fast'
    if power >= OCM_DC_POWER_KW:
        return 'dc', 'power_high'
    if 0 < power <= OCM_AC_POWER_KW:
        return 'ac', 'power_low'
    return 'ac', 'unclassified_default_ac'


def sorted_top(counter, key_fn, limit):
    """Deterministic top-N: descending count, then ascending name.

    Counter.most_common() breaks ties in insertion order, which produced
    month-to-month rank swaps between makes with identical registration counts.
    """
    items = sorted(counter.items(), key=lambda kv: (-kv[1], str(kv[0])))
    return [key_fn(k, v) for k, v in items[:limit]]

# Regional Grouping Map for Macro-Filtering
REGION_MAP = {
    'Kuala Lumpur': 'Klang Valley',
    'Selangor': 'Klang Valley',
    'Putrajaya': 'Klang Valley',
    'Penang': 'Northern',
    'Perak': 'Northern',
    'Kedah': 'Northern',
    'Perlis': 'Northern',
    'Johor': 'Southern',
    'Melaka': 'Southern',
    'Negeri Sembilan': 'Southern',
    'Pahang': 'East Coast',
    'Terengganu': 'East Coast',
    'Kelantan': 'East Coast',
    'Sabah': 'Borneo',
    'Sarawak': 'Borneo',
    'Labuan': 'Borneo'
}

# Strict Canonical Malaysian State Normalizer
def clean_state_strict(raw):
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip().rstrip(' ,.-/"\'')
    s_lower = s.lower()
    
    if 'johor' in s_lower:
        return 'Johor'
    elif 'kedah' in s_lower:
        return 'Kedah'
    elif 'kelantan' in s_lower:
        return 'Kelantan'
    elif 'mela' in s_lower or 'mala' in s_lower:
        return 'Melaka'
    elif 'sembilan' in s_lower:
        return 'Negeri Sembilan'
    elif 'pahang' in s_lower:
        return 'Pahang'
    elif 'penang' in s_lower or 'pinang' in s_lower:
        return 'Penang'
    elif 'perak' in s_lower:
        return 'Perak'
    elif 'perlis' in s_lower:
        return 'Perlis'
    elif 'sabah' in s_lower:
        return 'Sabah'
    elif 'sarawak' in s_lower:
        return 'Sarawak'
    elif 'selangor' in s_lower or 'shah alam' in s_lower or 'sungai buloh' in s_lower or 'subang' in s_lower or 'petaling' in s_lower:
        return 'Selangor'
    elif 'terengganu' in s_lower:
        return 'Terengganu'
    elif 'putrajaya' in s_lower:
        return 'Putrajaya'
    elif 'kuala lumpur' in s_lower or s_lower == 'kl' or 'wilayah persekutuan' in s_lower:
        return 'Kuala Lumpur'
    elif 'labuan' in s_lower:
        return 'Labuan'
    elif 'rakan niaga' in s_lower or 'corporate' in s_lower:
        return 'Corporate Fleet'
    return None

def _load_ocm_pois():
    """Return (poi_data, stats) from the OCM export, preferring live upstream data.

    The previous version short-circuited to the local cache whenever >=500 files
    were present, so a persisted cache would freeze the charging figures forever.
    The GitHub tree is now consulted for the authoritative POI list, so additions
    and removals are both reflected.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    stats = {'source': 'unknown', 'index_count': 0, 'from_cache': 0, 'from_remote': 0,
             'failed': 0, 'gone': 0}

    session = requests.Session()
    session.headers.update({'User-Agent': 'Malaysia-EV-Dashboard-Sync/2.0'})

    index_files = None
    try:
        print("  Retrieving OCM index from GitHub tree...")
        tree_api = 'https://api.github.com/repos/openchargemap/ocm-export/contents/data'
        r = session.get(tree_api, timeout=25)
        r.raise_for_status()
        my_entry = next((x for x in r.json() if x['name'] == 'MY'), None)
        if not my_entry:
            raise ValueError("'MY' directory not present in ocm-export repository")

        tree_url = f"https://api.github.com/repos/openchargemap/ocm-export/git/trees/{my_entry['sha']}"
        r_tree = session.get(tree_url, timeout=30)
        r_tree.raise_for_status()
        payload = r_tree.json()
        if payload.get('truncated'):
            # A truncated tree would silently drop stations.
            raise ValueError("GitHub git tree response was truncated")
        index_files = [t['path'] for t in payload.get('tree', []) if t['path'].endswith('.json')]
        stats['index_count'] = len(index_files)
        print(f"  Found {len(index_files)} Malaysian charging locations on OCM.")
    except Exception as e:
        add_warning(f"Could not read the OCM index ({e}); falling back to local cache only.")

    if index_files is None:
        cached = sorted(CACHE_DIR.glob('*.json'))
        if not cached:
            raise PipelineError("No OCM index and no cached POI files - charging data unavailable.")
        poi_data = []
        for cf in cached:
            try:
                with open(cf, 'r', encoding='utf-8') as f:
                    poi_data.append(json.load(f))
                    stats['from_cache'] += 1
            except Exception:
                stats['failed'] += 1
        stats['source'] = 'cache_only'
        if stats['failed']:
            add_warning(f"{stats['failed']} cached OCM files were unreadable.")
        return poi_data, stats

    full_refetch = OCM_FULL_REFETCH
    poi_data = []
    consecutive_failures = 0
    for fname in index_files:
        cache_path = CACHE_DIR / fname
        content = None
        origin = 'failed'

        if cache_path.exists() and not full_refetch:
            try:
                with open(cache_path, 'r', encoding='utf-8') as f:
                    content = json.load(f)
                    origin = 'cache'
            except Exception:
                content = None

        if content is None:
            raw_url = f'https://raw.githubusercontent.com/openchargemap/ocm-export/main/data/MY/{fname}'
            for attempt in range(3):
                try:
                    resp = session.get(raw_url, timeout=15)
                    if resp.status_code == 200:
                        content = resp.json()
                        tmp_path = Path(str(cache_path) + '.tmp')
                        with open(tmp_path, 'w', encoding='utf-8') as f:
                            json.dump(content, f)
                        os.replace(tmp_path, cache_path)
                        origin = 'remote'
                        break
                    if resp.status_code in (404, 410):
                        origin = 'gone'
                        break
                except Exception:
                    pass
                time.sleep(1.5 * (attempt + 1))

        if content is None:
            # A station deleted upstream, or one we could not download.
            if origin == 'gone':
                stats['gone'] += 1
                if cache_path.exists():
                    try:
                        os.remove(cache_path)
                    except OSError:
                        pass
            else:
                stats['failed'] += 1
                consecutive_failures += 1
                if consecutive_failures >= OCM_CONSECUTIVE_FAILURE_LIMIT:
                    # Almost certainly throttling or an outage; keep the cached copies
                    # below rather than burning the whole job budget on doomed requests.
                    raise PipelineError(
                        f"OCM downloads failed {consecutive_failures} times in row "
                        f"(limit {OCM_CONSECUTIVE_FAILURE_LIMIT}) - likely rate limiting or an outage."
                    )
                # Never let a transient download error erase a known station.
                if cache_path.exists():
                    try:
                        with open(cache_path, 'r', encoding='utf-8') as f:
                            content = json.load(f)
                            stats['failed'] -= 1
                            stats['from_cache'] += 1
                            poi_data.append(content)
                    except Exception:
                        add_warning(f"OCM POI {fname} failed to download and its cache is corrupt.")
            continue

        if origin == 'cache':
            stats['from_cache'] += 1
        else:
            stats['from_remote'] += 1
        consecutive_failures = 0
        poi_data.append(content)

    attempted = stats['from_remote'] + stats['from_cache'] + stats['failed']
    if attempted and (stats['failed'] / attempted) * 100 > OCM_MAX_FAILURE_PCT:
        raise PipelineError(
            f"OCM download failure rate {stats['failed']}/{attempted} exceeds "
            f"the {OCM_MAX_FAILURE_PCT}% budget - refusing to publish partial charging data."
        )
    stats['source'] = 'live_index'
    return poi_data, stats


def sync_ocm_charging_data():
    """Fetch and aggregate charging infrastructure from Open Charge Map export repository."""
    print("\nFetching Open Charge Map (OCM) Malaysia Infrastructure...")
    poi_data, ocm_stats = _load_ocm_pois()

    if len(poi_data) < 100:
        raise PipelineError(f"Only {len(poi_data)} OCM POIs resolved - implausibly low for Malaysia.")

    print(f"  Processing {len(poi_data)} charging stations...")
    
    total_stations = len(poi_data)
    total_bays = 0
    total_ac_connectors = 0
    total_dc_connectors = 0
    
    state_chargers = {}
    corridor_stats = {
        'PLUS North-South Expressway': {'stations': 0, 'bays': 0, 'ac': 0, 'dc': 0},
        'East Coast Expressway (LPT)': {'stations': 0, 'bays': 0, 'ac': 0, 'dc': 0},
        'Pan Borneo Highway': {'stations': 0, 'bays': 0, 'ac': 0, 'dc': 0},
        'Other Highway / R&R': {'stations': 0, 'bays': 0, 'ac': 0, 'dc': 0},
        'Urban & Destination': {'stations': 0, 'bays': 0, 'ac': 0, 'dc': 0}
    }
    cpo_counter = Counter()
    classifier_audit = Counter()

    for poi in poi_data:
        addr = poi.get('AddressInfo') or {}
        raw_state = addr.get('StateOrProvince', '')
        state = clean_state_strict(raw_state) or 'Other/Unknown'
        
        num_points = poi.get('NumberOfPoints') or 0
        connections = poi.get('Connections') or []
        
        station_ac = 0
        station_dc = 0
        
        for conn in connections:
            if not isinstance(conn, dict):
                continue
            qty = conn.get('Quantity') or 1
            # The export carries numeric reference IDs, not embedded title objects,
            # so title matching alone previously classified every connector as AC.
            kind, reason = classify_connector(conn)
            classifier_audit[reason] += 1
            if kind == 'dc':
                station_dc += qty
            else:
                station_ac += qty
                
        effective_bays = max(num_points, (station_ac + station_dc), 1)
        total_bays += effective_bays
        total_ac_connectors += station_ac
        total_dc_connectors += station_dc

        if state not in state_chargers:
            state_chargers[state] = {
                'stations': 0,
                'bays': 0,
                'ac': 0,
                'dc': 0,
                'cpos': Counter()
            }
            
        state_chargers[state]['stations'] += 1
        state_chargers[state]['bays'] += effective_bays
        state_chargers[state]['ac'] += station_ac
        state_chargers[state]['dc'] += station_dc

        # Corridor detection
        title_addr = f"{addr.get('Title', '')} {addr.get('AddressLine1', '')} {addr.get('AccessComments', '')}".lower()
        if 'plus' in title_addr or 'north-south' in title_addr or 'nse' in title_addr:
            target_corridor = 'PLUS North-South Expressway'
        elif 'lpt' in title_addr or 'karak' in title_addr or 'east coast' in title_addr:
            target_corridor = 'East Coast Expressway (LPT)'
        elif 'pan borneo' in title_addr:
            target_corridor = 'Pan Borneo Highway'
        elif any(k in title_addr for k in ['r&r', 'rnr', 'lebuhraya', 'highway', 'layby', 'rest area']):
            target_corridor = 'Other Highway / R&R'
        else:
            target_corridor = 'Urban & Destination'
            
        corridor_stats[target_corridor]['stations'] += 1
        corridor_stats[target_corridor]['bays'] += effective_bays
        corridor_stats[target_corridor]['ac'] += station_ac
        corridor_stats[target_corridor]['dc'] += station_dc

        # Detect CPO
        op_info = poi.get('OperatorInfo') or {}
        op_title = op_info.get('Title') or ''
        combined_text = f"{op_title} {title_addr}".lower()
        
        cpo_name = 'Independent / Other'
        if 'gentari' in combined_text:
            cpo_name = 'Gentari'
        elif 'chargev' in combined_text or 'chargEV' in title_addr:
            cpo_name = 'chargEV'
        elif 'jomcharge' in combined_text:
            cpo_name = 'JomCharge'
        elif 'shell' in combined_text:
            cpo_name = 'Shell Recharge'
        elif 'tesla' in combined_text:
            cpo_name = 'Tesla Supercharger'
        elif 'kini' in combined_text or 'parkeasy' in combined_text:
            cpo_name = 'ParkEasy'
        elif 'dcsx' in combined_text or 'dc hand' in combined_text:
            cpo_name = 'DC Hand'
            
        cpo_counter[cpo_name] += 1
        state_chargers[state]['cpos'][cpo_name] += 1

    # Declaration order is intentional: it is the editorial order the corridor chart
    # expects, and dict order is stable, so emitted JSON stays deterministic.
    corridor_list = [
        {"corridor": k, "stations": v['stations'], "bays": v['bays'], "ac": v['ac'], "dc": v['dc']}
        for k, v in corridor_stats.items()
    ]

    cleaned_state_chargers = {}
    for st in sorted(state_chargers):
        data = state_chargers[st]
        if st != 'Other/Unknown':
            cleaned_state_chargers[st] = {
                'stations': data['stations'],
                'bays': data['bays'],
                'ac': data['ac'],
                'dc': data['dc'],
                'top_cpos': sorted_top(data['cpos'], lambda k, v: {"name": k, "count": v}, 4)
            }

    total_connectors = total_ac_connectors + total_dc_connectors
    if total_connectors == 0:
        raise PipelineError("OCM produced zero connectors - refusing to publish empty charging data.")
    if total_dc_connectors == 0:
        # Malaysia has hundreds of DC fast chargers. Zero here previously meant the
        # AC/DC matcher had silently broken, and the bogus value shipped for months.
        raise PipelineError(
            "OCM classified zero DC connectors, which is impossible for Malaysia. "
            f"Classifier audit: {dict(classifier_audit)}. "
            "Check that OCM reference IDs still match OCM_*_ONLY constants."
        )

    dc_share_pct = round((total_dc_connectors / total_connectors) * 100, 1)
    if not (1 <= dc_share_pct <= 90):
        add_warning(f"DC share of {dc_share_pct}% is outside the expected 1-90% band for Malaysia.")

    RUN_HEALTH['charging'] = {
        'source': ocm_stats.get('source'),
        'index_count': ocm_stats.get('index_count'),
        'from_cache': ocm_stats.get('from_cache'),
        'from_remote': ocm_stats.get('from_remote'),
        'download_failed': ocm_stats.get('failed'),
        'removed_upstream': ocm_stats.get('gone'),
        'total_connectors': total_connectors,
        'classifier_audit': dict(sorted(classifier_audit.items(), key=lambda kv: (-kv[1], kv[0]))),
        'dc_share_pct': dc_share_pct,
    }

    return {
        'total_stations': total_stations,
        'total_bays': total_bays,
        'total_ac': total_ac_connectors,
        'total_dc': total_dc_connectors,
        'corridors': corridor_list,
        'state_chargers': cleaned_state_chargers,
        'top_cpos': sorted_top(cpo_counter, lambda k, v: {"name": k, "count": v}, 6),
        'netr_target': 10000,
        'netr_progress': round((total_bays / 10000) * 100, 1)
    }

def required_columns_for(key):
    """Per-dataset column contract, matched to what the frontend reads from parquet."""
    base = {'date', 'fuel', 'is_ev', 'is_hybrid'}
    if key == 'fuel_types':
        return base | {'type', 'registrations'}
    return base | {'maker', 'state'}


def _normalize_dataset(df, key):
    """Apply the exact transformations that produced the committed parquet files."""
    df = df.copy()
    df.columns = [str(c).strip().lower() for c in df.columns]
    for alias in ('date_reg', 'date_of_reg', 'registration_date'):
        if alias in df.columns:
            df = df.rename(columns={alias: 'date'})
    if 'date' not in df.columns:
        raise PipelineError(f"{key}: upstream has no date column (found {list(df.columns)})")
    if 'fuel' not in df.columns:
        raise PipelineError(f"{key}: upstream has no fuel column (found {list(df.columns)})")

    if not pd.api.types.is_datetime64_any_dtype(df['date']):
        try:
            df['date'] = pd.to_datetime(df['date'], errors='coerce', format='mixed')
        except (TypeError, ValueError):
            # pandas < 2.0 has no 'mixed' format.
            df['date'] = pd.to_datetime(df['date'], errors='coerce')
    unparsed = int(df['date'].isna().sum())
    if unparsed:
        if unparsed == len(df):
            raise PipelineError(f"{key}: every date failed to parse")
        add_warning(f"{key}: dropped {unparsed:,} rows with unparseable dates.")
        df = df[df['date'].notna()]

    fuel_text = df['fuel'].astype(str)
    df['is_ev'] = fuel_text.str.contains('Electric', case=False, na=False)
    df['is_hybrid'] = fuel_text.str.contains('Hybrid', case=False, na=False)
    return df


def _ensure_derived_columns(df, key):
    """Re-derive is_ev/is_hybrid for a snapshot that predates those columns."""
    if not {'is_ev', 'is_hybrid'}.issubset(df.columns) and 'fuel' in df.columns:
        fuel_text = df['fuel'].astype(str)
        df['is_ev'] = fuel_text.str.contains('Electric', case=False, na=False)
        df['is_hybrid'] = fuel_text.str.contains('Hybrid', case=False, na=False)
    return df


def _validate_dataset(df, key, baseline_rows, baseline_ev=None, baseline_hybrid=None):
    """Hard gates that must hold before a dataset is trusted or persisted."""
    if df is None or len(df) == 0:
        raise PipelineError(f"{key}: dataset is empty")

    missing = required_columns_for(key) - set(df.columns)
    if missing:
        raise PipelineError(f"{key}: missing required columns {sorted(missing)} (schema drift?)")

    if baseline_rows:
        # A partial/truncated upstream file must never overwrite a complete snapshot.
        drop_pct = ((baseline_rows - len(df)) / baseline_rows) * 100
        if drop_pct > ROW_DROP_TOLERANCE:
            raise PipelineError(
                f"{key}: upstream returned {len(df):,} rows vs {baseline_rows:,} in the "
                f"snapshot ({drop_pct:.1f}% drop > {ROW_DROP_TOLERANCE}% tolerance)"
            )

    if key != 'fuel_types':
        ev_rows = int(df['is_ev'].sum())
        if ev_rows == 0:
            raise PipelineError(f"{key}: zero EV rows detected - fuel encoding likely changed")
        # Row count can stay identical while the fuel encoding shifts, which would
        # collapse ev_total without tripping the row guard, so check the split too.
        for label, new_count, baseline in (('EV', ev_rows, baseline_ev),
                                           ('hybrid', int(df['is_hybrid'].sum()), baseline_hybrid)):
            if baseline:
                drop_pct = ((baseline - new_count) / baseline) * 100
                if drop_pct > ROW_DROP_TOLERANCE:
                    raise PipelineError(
                        f"{key}: {label} rows fell {drop_pct:.1f}% vs the snapshot "
                        f"({new_count:,} vs {baseline:,}) - fuel classification likely changed"
                    )


def _dataset_health(df, key, source):
    max_date = df['date'].max()
    age_days = None
    if pd.notna(max_date):
        age_days = (pd.Timestamp.now().normalize() - pd.Timestamp(max_date).normalize()).days

    health = {
        'source': source,
        'rows': int(len(df)),
        'ev_rows': int(df['is_ev'].sum()),
        'hybrid_rows': int(df['is_hybrid'].sum()),
        'max_date': pd.Timestamp(max_date).strftime('%Y-%m-%d') if pd.notna(max_date) else None,
        'age_days': int(age_days) if age_days is not None else None,
    }

    # Only open datasets can be "stale"; closed historical years always end in December.
    is_open = key == 'fuel_types' or key == str(datetime.now().year)
    budget = FUEL_TYPES_MAX_STALE_DAYS if key == 'fuel_types' else MAX_STALE_DAYS
    health['stale'] = bool(is_open and age_days is not None and age_days > budget)
    health['stale_budget_days'] = budget if is_open else None
    if health['stale']:
        detail = (f"{key}: newest row is {age_days} days old, beyond the {budget}-day "
                  "freshness budget - upstream publication may have stopped.")
        if source == 'upstream':
            # We did refresh; upstream itself has nothing new, so this is a real outage
            # at the source and must not pass as a healthy monthly sync.
            RUN_HEALTH['errors'].append(detail)
        else:
            # A deliberate snapshot fallback is already reported as degraded.
            add_warning(detail)
    return health


def sync_data():
    print("Starting Malaysia EV Multi-Year (2022-2026) Sync & Aggregation...")

    current_year = str(datetime.now().year)
    if current_year not in CAR_YEARS:
        add_warning(
            f"DATA_SOURCES does not cover the current year {current_year} "
            f"(configured: {CAR_YEARS}). Add the new dataset so the dashboard keeps moving."
        )
    
    if not OUTPUT_DIR.exists():
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    all_years_data = []

    # 1. Process Registrations Datasets for 2022 through 2026
    # Refreshed frames are buffered and written only once every source validates, so a
    # failed run cannot leave public/data/ half updated for someone to commit blindly.
    pending_writes = []
    for year, url in DATA_SOURCES.items():
        print(f"Processing {year} dataset...")
        local_clean_file = OUTPUT_DIR / f"cars_{year}_clean.parquet"

        snapshot_rows = snapshot_ev = snapshot_hybrid = None
        if local_clean_file.exists():
            try:
                base = pd.read_parquet(local_clean_file, columns=['date', 'is_ev', 'is_hybrid'])
                snapshot_rows = len(base)
                snapshot_ev = int(base['is_ev'].sum())
                snapshot_hybrid = int(base['is_hybrid'].sum())
            except Exception as exc:
                add_warning(f"{year}: committed snapshot unreadable ({exc}); refetching from upstream.")

        df = None
        source = None

        # Upstream is consulted FIRST. The previous order (local file wins) meant the
        # parquet committed to this repo was replayed forever and the dashboard froze on
        # the 2026-05-20 snapshot while DOSM had data through 2026-11-30.
        if FORCE_REFRESH:
            try:
                print(f"  Fetching from upstream: {url}")
                fetched = _normalize_dataset(fetch_upstream_parquet(url), year)
                _validate_dataset(fetched, year, snapshot_rows, snapshot_ev, snapshot_hybrid)
                df = fetched
                source = 'upstream'
                # Shallow copy on purpose: below we add year/region and canonicalise
                # state for aggregation. The published parquet must keep the raw
                # upstream state names and the original 9-column schema, otherwise the
                # refreshed file silently changes shape for the hyparquet reader.
                pending_writes.append((df.copy(deep=False), local_clean_file))
                print(f"  Refreshed {len(df):,} rows from upstream.")
            except PipelineError as exc:
                # A payload that fails validation is more dangerous than no payload.
                RUN_HEALTH['errors'].append(f"{year}: upstream payload rejected ({exc}).")
                add_warning(f"{year}: upstream payload rejected; this run will not publish.")
                continue
            except Exception as exc:
                df = None
                detail = f"{type(exc).__name__}: {exc}"
                if local_clean_file.exists() and ALLOW_STALE_FALLBACK:
                    add_warning(f"{year}: upstream fetch failed ({detail}); "
                                "ALLOW_STALE_FALLBACK=1, publishing the committed snapshot deliberately.")
                else:
                    RUN_HEALTH['errors'].append(
                        f"{year}: upstream fetch failed ({detail}); refusing to re-publish a frozen snapshot. "
                        "Set ALLOW_STALE_FALLBACK=1 to accept stale data explicitly."
                    )
                    continue

        if df is None and local_clean_file.exists():
            try:
                df = _ensure_derived_columns(pd.read_parquet(local_clean_file), year)
                _validate_dataset(df, year, None)
                source = 'committed_snapshot'
            except Exception as exc:
                RUN_HEALTH['errors'].append(f"{year}: committed snapshot failed validation ({exc}).")
                df = None

        if df is None:
            continue

        if source == 'committed_snapshot':
            add_warning(f"{year}: using the snapshot already committed to this repo, NOT refreshed upstream data.")

        RUN_HEALTH['datasets'][year] = _dataset_health(df, year, source)

        df['year'] = year
        if 'state' in df.columns:
            df['state'] = df['state'].apply(clean_state_strict)
            df['region'] = df['state'].map(REGION_MAP).fillna('Other')
        all_years_data.append(df)

    if not all_years_data:
        raise PipelineError("No dataset could be loaded; refusing to generate empty summaries.")

    if RUN_HEALTH['errors']:
        # Fail before any aggregation artefact reaches disk.
        raise PipelineError("Dataset acquisition incomplete: " + " | ".join(RUN_HEALTH['errors'][:5]))

    year_dfs = {d['year'].iloc[0]: d for d in all_years_data if d['year'].iloc[0] in CAR_YEARS}
    combined_df = pd.concat(list(year_dfs.values()))
    
    # 2. BEV vs Hybrid Quarterly National Time-Series (2022 to 2026)
    print("\nProcessing BEV vs Hybrid Time-Series (2022-2026)...")
    quarterly_national = []
    try:
        fuel_df = next(d for d in all_years_data if d['year'].iloc[0] == 'fuel_types')
        fuel_df['date'] = pd.to_datetime(fuel_df['date'])
        
        df_timeseries = fuel_df[(fuel_df['date'] >= '2022-01-01') & (fuel_df['type'] == 'all_types')]
        df_bev_phev = df_timeseries[df_timeseries['fuel'].isin(['electric', 'hybrid'])].copy()
        
        df_bev_phev['quarter'] = df_bev_phev['date'].dt.to_period('Q').astype(str)
        q_pivot = df_bev_phev.pivot_table(index='quarter', columns='fuel', values='registrations', aggfunc='sum').fillna(0)
        
        for q, row in q_pivot.iterrows():
            quarterly_national.append({
                'period': str(q),
                'bev': int(row.get('electric', 0)),
                'hybrid': int(row.get('hybrid', 0)),
                'total_ev': int(row.get('electric', 0) + row.get('hybrid', 0))
            })
    except Exception as e:
        RUN_HEALTH['errors'].append(
            f"quarterly_trends: fuel time-series generation failed ({type(e).__name__}: {e})"
        )

    if not quarterly_national:
        RUN_HEALTH['errors'].append(
            "quarterly_trends: national BEV/hybrid series is empty - the main dashboard "
            "chart would render nothing (check the 'type'/'fuel' encodings upstream)"
        )

    if RUN_HEALTH['errors']:
        raise PipelineError("Aggregation produced unusable sections: "
                            + " | ".join(RUN_HEALTH['errors'][:5]))

    # 2b. State & Region Quarterly Trends
    print("Generating State and Regional Quarterly Trends...")
    combined_df['quarter'] = combined_df['date'].dt.to_period('Q').astype(str)
    
    trends_by_state = {}
    # sorted() keeps emitted key order stable between runs.
    valid_states = sorted(s for s in combined_df['state'].dropna().unique() if s != 'Corporate Fleet')
    
    for st in valid_states:
        st_df = combined_df[combined_df['state'] == st]
        quarters = sorted(st_df['quarter'].unique().tolist())
        st_series = []
        for q in quarters:
            q_data = st_df[st_df['quarter'] == q]
            b_cnt = int(q_data[q_data['is_ev']].shape[0])
            h_cnt = int(q_data[q_data['is_hybrid']].shape[0])
            st_series.append({
                'period': str(q),
                'bev': b_cnt,
                'hybrid': h_cnt,
                'total_ev': b_cnt + h_cnt
            })
        trends_by_state[st] = st_series

    trends_by_region = {}
    macro_regions = ['Klang Valley', 'Northern', 'Southern', 'East Coast', 'Borneo']
    for reg in macro_regions:
        reg_df = combined_df[combined_df['region'] == reg]
        quarters = sorted(reg_df['quarter'].unique().tolist())
        reg_series = []
        for q in quarters:
            q_data = reg_df[reg_df['quarter'] == q]
            b_cnt = int(q_data[q_data['is_ev']].shape[0])
            h_cnt = int(q_data[q_data['is_hybrid']].shape[0])
            reg_series.append({
                'period': str(q),
                'bev': b_cnt,
                'hybrid': h_cnt,
                'total_ev': b_cnt + h_cnt
            })
        trends_by_region[reg] = reg_series

    # 3. Multi-Dimensional Top Makes (By Year, Region, State)
    print("Generating Multi-Dimensional Top EV Makes (2022-2026)...")
    def get_top_makes_list(df_subset, n=7):
        if df_subset.empty:
            return []
        counter = Counter(df_subset['maker'].astype(str).str.title())
        # sorted_top keeps rank stable when two makes tie on count.
        top = sorted_top(counter, lambda k, v: (k, v), n)
        total_sub = sum(v for _, v in top)
        return [
            {
                "make": k,
                "count": int(v),
                "share": round((v / total_sub) * 100, 1) if total_sub > 0 else 0
            }
            for k, v in top
        ]

    ev_combined = combined_df[combined_df['is_ev']].copy()
    
    top_makes_by_year = {
        'all': get_top_makes_list(ev_combined, 8)
    }
    for yr in CAR_YEARS:
        if yr in year_dfs:
            yr_ev = year_dfs[yr][year_dfs[yr]['is_ev']]
            top_makes_by_year[yr] = get_top_makes_list(yr_ev, 8)

    top_makes_by_region = {}
    for reg in macro_regions:
        reg_ev = ev_combined[ev_combined['region'] == reg]
        top_makes_by_region[reg] = get_top_makes_list(reg_ev, 6)

    top_makes_by_state = {}
    for st in valid_states:
        st_ev = ev_combined[ev_combined['state'] == st]
        top_makes_by_state[st] = get_top_makes_list(st_ev, 6)

    # 4. Fetch Charging Infrastructure
    try:
        charging_infra = sync_ocm_charging_data()
    except PipelineError as exc:
        if not ALLOW_PARTIAL:
            raise
        # Only reachable when an operator deliberately opts in via ALLOW_PARTIAL=1.
        add_warning(f"Charging data unavailable ({exc}); publishing EMERGENCY constants because ALLOW_PARTIAL=1.")
        emergency_total = EMERGENCY_OCM_FALLBACK['total_ac'] + EMERGENCY_OCM_FALLBACK['total_dc']
        RUN_HEALTH['charging'].update({
            'emergency_fallback_used': True,
            'source': 'emergency_constants',
            'classifier_audit': {},
            'total_connectors': emergency_total,
            'dc_share_pct': round(EMERGENCY_OCM_FALLBACK['total_dc'] / emergency_total * 100, 1),
        })
        charging_infra = dict(EMERGENCY_OCM_FALLBACK)

    # 5. Annual Stats & KPIs (2022 to 2026)
    annual_stats = {}
    cumulative_evs = 0
    cumulative_hybrids = 0
    cumulative_tiv = 0
    
    for yr in CAR_YEARS:
        if yr in year_dfs:
            df_y = year_dfs[yr]
            t_cars = int(len(df_y))
            e_cnt = int(df_y['is_ev'].sum())
            h_cnt = int(df_y['is_hybrid'].sum())
            cumulative_evs += e_cnt
            cumulative_hybrids += h_cnt
            cumulative_tiv += t_cars
            
            annual_stats[yr] = {
                'total_cars': t_cars,
                'ev_total': e_cnt,
                'hybrid_total': h_cnt,
                'ev_share_tiv': round((e_cnt / t_cars) * 100, 2) if t_cars > 0 else 0
            }

    # Calculate YoY for each year, skipping any year that failed to load instead of
    # raising a KeyError deep inside the run.
    years_order = [yr for yr in CAR_YEARS if yr in annual_stats]
    if len(years_order) != len(CAR_YEARS):
        add_warning(
            f"Only {len(years_order)} of {len(CAR_YEARS)} configured years loaded: "
            f"{years_order}. Cumulative KPIs cover this reduced window."
        )
    current_year = str(datetime.now().year)
    for idx, yr in enumerate(years_order):
        if idx == 0:
            annual_stats[yr]['yoy_growth'] = 100.0
            continue
        prev_yr = years_order[idx - 1]
        prev_ev = annual_stats[prev_yr]['ev_total']
        curr_ev = annual_stats[yr]['ev_total']
        if yr == current_year and yr in year_dfs and prev_yr in year_dfs:
            # Normalized period comparison for YTD
            max_m = int(year_dfs[yr]['date'].dt.month.max())
            prev_period = year_dfs[prev_yr][year_dfs[prev_yr]['is_ev'] & (year_dfs[prev_yr]['date'].dt.month <= max_m)]
            ev_prev_period = int(prev_period.shape[0])
            if ev_prev_period > 0:
                growth = round(((curr_ev - ev_prev_period) / ev_prev_period) * 100, 1)
            else:
                add_warning(f"{yr}: no comparable {prev_yr} YTD window through month {max_m}; reporting 0.0 rather than a placeholder.")
                growth = 0.0
        else:
            growth = round(((curr_ev - prev_ev) / prev_ev) * 100, 1) if prev_ev > 0 else 0.0
        annual_stats[yr]['yoy_growth'] = growth

    if cumulative_evs <= 0:
        raise PipelineError(f"Cumulative EV count is {cumulative_evs}; registration data looks broken.")

    ev_bays = int(charging_infra.get('total_bays') or 0)
    if ev_bays <= 0:
        raise PipelineError("Charging bay total is zero; refusing to publish misleading infrastructure KPIs.")
    ev_to_charger_ratio = round(cumulative_evs / ev_bays, 1)

    stats = {
        'total_evs_cumulative': cumulative_evs,
        'total_hybrids_cumulative': cumulative_hybrids,
        'total_tiv_cumulative': cumulative_tiv,
        'ev_share_tiv_cumulative': round((cumulative_evs / cumulative_tiv) * 100, 2) if cumulative_tiv > 0 else 0,
        'annual': annual_stats,
        'charging_bays': ev_bays,
        'charging_stations': int(charging_infra.get('total_stations') or 0),
        'total_ac_bays': int(charging_infra.get('total_ac') or 0),
        'total_dc_bays': int(charging_infra.get('total_dc') or 0),
        'ev_to_charger_ratio': ev_to_charger_ratio,
        'netr_target': 10000,
        'netr_progress': round((ev_bays / 10000) * 100, 1),
        'last_updated': pd.Timestamp.now().strftime('%Y-%m-%d %H:%M:%S')
    }

    # 6. Infrastructure Parity & State Table Consolidation
    state_chargers = charging_infra.get('state_chargers', {})
    
    canonical_state_list = [
        'Johor', 'Kedah', 'Kelantan', 'Melaka', 'Negeri Sembilan',
        'Pahang', 'Penang', 'Perak', 'Perlis', 'Sabah', 'Sarawak',
        'Selangor', 'Terengganu', 'Kuala Lumpur', 'Putrajaya', 'Labuan',
        'Corporate Fleet'
    ]

    # Precalculate state EV totals across all years and by year
    state_ev_by_year = {}
    for yr in CAR_YEARS:
        if yr in year_dfs:
            state_ev_by_year[yr] = year_dfs[yr][year_dfs[yr]['is_ev']]['state'].value_counts().to_dict()

    state_ev_cumulative = ev_combined['state'].value_counts().to_dict()
    state_hybrid_cumulative = combined_df[combined_df['is_hybrid']]['state'].value_counts().to_dict()

    state_table = []
    parity_matrix = []

    for st in canonical_state_list:
        tot_ev = int(state_ev_cumulative.get(st, 0))
        hybrids = int(state_hybrid_cumulative.get(st, 0))
        
        ch_info = state_chargers.get(st, {'stations': 0, 'bays': 0, 'ac': 0, 'dc': 0})
        bays = ch_info.get('bays', 0)
        ac_bays = ch_info.get('ac', 0)
        dc_bays = ch_info.get('dc', 0)
        
        ratio = round(tot_ev / bays, 1) if bays > 0 else (tot_ev if tot_ev > 0 else 0)
        
        # Parity calculation
        ev_share_pct = round((tot_ev / cumulative_evs) * 100, 2) if cumulative_evs > 0 else 0
        charger_share_pct = round((bays / ev_bays) * 100, 2) if ev_bays > 0 else 0
        parity_gap = round(charger_share_pct - ev_share_pct, 2)
        
        if parity_gap > 1.5:
            status = 'Surplus (Corridor)'
        elif parity_gap < -2.0:
            status = 'Deficit (Underserved)'
        else:
            status = 'Balanced'

        ev25 = int(state_ev_by_year.get('2025', {}).get(st, 0))
        ev26 = int(state_ev_by_year.get('2026', {}).get(st, 0))
        growth = round(((ev26 - ev25) / ev25) * 100, 1) if ev25 > 0 else 0.0

        reg = REGION_MAP.get(st, 'Other')

        if tot_ev > 0 or bays > 0:
            state_row = {
                'state': st,
                'region': reg,
                'bev_registrations': tot_ev,
                'hybrid_registrations': hybrids,
                'total_electrified': tot_ev + hybrids,
                'charging_bays': bays,
                'charging_stations': ch_info.get('stations', 0),
                'ac_bays': ac_bays,
                'dc_bays': dc_bays,
                'ev_charger_ratio': ratio,
                'ev_share_pct': ev_share_pct,
                'charger_share_pct': charger_share_pct,
                'parity_gap': parity_gap,
                'parity_status': status,
                'growth_rate': growth,
                'yearly_bev': {yr: int(state_ev_by_year.get(yr, {}).get(st, 0)) for yr in CAR_YEARS}
            }
            state_table.append(state_row)
            
            if st != 'Corporate Fleet':
                parity_matrix.append({
                    'state': st,
                    'region': reg,
                    'ev_count': tot_ev,
                    'ev_share_pct': ev_share_pct,
                    'bays': bays,
                    'charger_share_pct': charger_share_pct,
                    'parity_gap': parity_gap,
                    'status': status
                })

    state_table.sort(key=lambda x: (-x['total_electrified'], x['state']))
    parity_matrix.sort(key=lambda x: (-x['ev_count'], x['state']))

    # 7. Milestone Annotations for Timeline
    milestones = {
        '2022': 'Budget 2022 Duty-Free CBU Exemption takes effect; EV registrations cross 3,000.',
        '2023': 'BYD Atto 3 volume deliveries; NETR targets 10,000 charging bays by 2025.',
        '2024': 'Tesla launches Model 3 & Model Y deliveries; BYD Seal reaches volume scale.',
        '2025': 'Mainstream adoption expands; Chery Omoda E5 and corporate EV fleets launch.',
        '2026': 'National OEM era arrives: Proton e.MAS 7 surges to the #1 EV position in Malaysia.',
        'all': '2022–2026 Electrification Transition: From luxury niche to national mass-market mobility.'
    }

    # 8. Output Summary JSON
    quarterly_by_year = {
        yr: [q for q in quarterly_national if str(q['period']).startswith(yr)] for yr in CAR_YEARS
    }

    output_payload = {
        'stats': stats,
        'milestones': milestones,
        'quarterly_trends': {
            'all': quarterly_national,
            **quarterly_by_year,
            'by_region': trends_by_region,
            'by_state': trends_by_state
        },
        'top_makes': {
            'by_year': top_makes_by_year,
            'by_region': top_makes_by_region,
            'by_state': top_makes_by_state
        },
        'parity_matrix': parity_matrix,
        'charging_infra': charging_infra,
        'state_table': state_table,
        'pipeline_health': RUN_HEALTH
    }

    # 9. Final gates: nothing is published until every check passes.
    for required_key in ('stats', 'quarterly_trends', 'top_makes', 'state_table', 'charging_infra'):
        if not output_payload.get(required_key):
            raise PipelineError(f"Output payload section '{required_key}' is missing or empty.")
    if not output_payload['quarterly_trends']['all']:
        raise PipelineError("quarterly_trends.all is empty; the main chart would render nothing.")
    if stats['total_ac_bays'] + stats['total_dc_bays'] <= 0:
        raise PipelineError("AC and DC bay totals are both zero in the emitted payload.")
    if RUN_HEALTH['errors']:
        raise PipelineError("Unresolved data-quality errors: "
                            + " | ".join(RUN_HEALTH['errors'][:5]))

    # 10. Publish. Parquet first so the JSON never references a missing snapshot.
    # Validate every frame against the published contract before touching the disk.
    for i, (frame, dest) in enumerate(pending_writes):
        contract = _assert_persist_schema(frame, dest)
        if contract is not None and list(frame.columns) != contract:
            # Same columns, reordered upstream: keep the published order byte-stable.
            pending_writes[i] = (frame.reindex(columns=contract), dest)
    for frame, dest in pending_writes:
        atomic_write_parquet(frame, dest)

    output_path = OUTPUT_DIR / 'summary_stats.json'
    tmp_path = Path(str(output_path) + '.tmp')
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(output_payload, f, indent=2)
    with open(tmp_path, 'r', encoding='utf-8') as f:
        json.load(f)  # round-trip check before replacing the published file
    os.replace(tmp_path, output_path)

    print(f"\nSuccessfully generated {output_path.name} with "
          f"{len(years_order)}-Year ({CAR_YEARS[0]}-{CAR_YEARS[-1]}) multi-dimensional slices!")
    print(f"  Total Cumulative Registered EVs: {cumulative_evs:,}")
    print(f"  Total Verified Charging Bays: {ev_bays:,}")
    print(f"  AC / DC connectors: {stats['total_ac_bays']:,} / {stats['total_dc_bays']:,} "
          f"({RUN_HEALTH['charging'].get('dc_share_pct', 0)}% DC)")
    print(f"  Charging source: {RUN_HEALTH['charging'].get('source')}")
    for yr, health in RUN_HEALTH['datasets'].items():
        print(f"  {yr}: {health['rows']:,} rows, newest {health['max_date']} [{health['source']}]")
    print(f"  Top Makes by Year keys: {list(top_makes_by_year.keys())}")
    print(f"  Parity Matrix Records: {len(parity_matrix)}")
    if RUN_HEALTH['warnings']:
        print(f"  {len(RUN_HEALTH['warnings'])} warning(s) recorded in pipeline_health.")


if __name__ == "__main__":
    try:
        sync_data()
    except PipelineError as exc:
        print(f"\nDATA SYNC FAILED: {exc}", file=sys.stderr)
        for warning in RUN_HEALTH['warnings']:
            print(f"  - {warning}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:  # never exit 0 on an unexpected crash
        print(f"\nDATA SYNC FAILED (unexpected): {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
