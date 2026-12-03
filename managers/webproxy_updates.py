"""WEB proxy update tracking: what runs on a server vs. what is available.

Three parts of the stack age independently:
  - relay: tproxy-server built from a pinned commit (ARG TPROXY_REF). Upstream
    has no releases or tags, only commits on master, so versions are commits.
  - backend: ghcr.io/telemt/telemt:latest, compared by image digest.
  - caddy: caddy:2-alpine, compared by image digest.

Two kinds of "new":
  - update: the server is behind what the panel ships (pin / registry tag).
    Safe to apply from the panel.
  - upstream: tproxy-server master is ahead of the panel's pin. Needs a review
    and a pin bump in the repo first; never rolled out automatically.
"""

import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

import httpx

logger = logging.getLogger(__name__)

TPROXY_REPO = 'telegramdesktop/tproxy-server'
TPROXY_BRANCH = 'HEAD'  # the repo's default branch (master today)
GITHUB_API = 'https://api.github.com'

# image as written in docker-compose.yml -> (token url, manifest url)
REGISTRY_IMAGES = {
    'backend': ('ghcr.io/telemt/telemt:latest',
                'https://ghcr.io/token?scope=repository:telemt/telemt:pull',
                'https://ghcr.io/v2/telemt/telemt/manifests/latest'),
    'caddy': ('caddy:2-alpine',
              'https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/caddy:pull',
              'https://registry-1.docker.io/v2/library/caddy/manifests/2-alpine'),
}
MANIFEST_ACCEPT = ', '.join([
    'application/vnd.oci.image.index.v1+json',
    'application/vnd.docker.distribution.manifest.list.v2+json',
    'application/vnd.oci.image.manifest.v1+json',
    'application/vnd.docker.distribution.manifest.v2+json',
])

UPSTREAM_TTL = 3600          # GitHub without a token: 60 requests/hour
MAX_COMMITS_SHOWN = 30

_REF_RE = re.compile(r'^\s*ARG\s+TPROXY_REF=([0-9a-fA-F]{7,40})\s*$', re.MULTILINE)
_ASSETS = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'protocol_webproxy')

_cache_lock = threading.Lock()
_upstream_cache = {'checked_at': 0.0, 'data': None}
_compare_cache = {}           # (base, head) -> (ts, result)


def parse_ref(dockerfile_text):
    m = _REF_RE.search(dockerfile_text or '')
    return m.group(1).lower() if m else None


def pinned_ref():
    """The relay commit this panel build ships."""
    try:
        with open(os.path.join(_ASSETS, 'Dockerfile'), encoding='utf-8') as fh:
            return parse_ref(fh.read())
    except OSError:
        return None


def same_ref(a, b):
    """Refs may be short or full SHAs."""
    if not a or not b:
        return False
    a, b = a.lower(), b.lower()
    return a.startswith(b) or b.startswith(a)


def _commit_brief(c):
    return {
        'sha': c['sha'],
        'date': ((c.get('commit') or {}).get('committer') or {}).get('date', ''),
        'message': ((c.get('commit') or {}).get('message') or '').split('\n')[0][:200],
        'url': c.get('html_url', ''),
    }


def _github_get(client, path):
    r = client.get(f'{GITHUB_API}{path}', headers={'Accept': 'application/vnd.github+json'})
    r.raise_for_status()
    return r.json()


def compare_commits(base, head, client=None):
    """Commits in head that base lacks (oldest first), cached per pair."""
    if not base or not head or same_ref(base, head):
        return {'ahead_by': 0, 'commits': []}
    key = (base.lower(), head.lower())
    with _cache_lock:
        hit = _compare_cache.get(key)
        if hit and time.time() - hit[0] < UPSTREAM_TTL:
            return hit[1]
    own = client is None
    client = client or httpx.Client(timeout=15.0)
    try:
        data = _github_get(client, f'/repos/{TPROXY_REPO}/compare/{base}...{head}')
    finally:
        if own:
            client.close()
    result = {
        'ahead_by': int(data.get('ahead_by') or 0),
        'behind_by': int(data.get('behind_by') or 0),
        'commits': [_commit_brief(c) for c in (data.get('commits') or [])][-MAX_COMMITS_SHOWN:],
    }
    with _cache_lock:
        _compare_cache[key] = (time.time(), result)
    return result


def cached_compare(base, head):
    """compare_commits result if already fetched, else None. No network."""
    if not base or not head:
        return None
    if same_ref(base, head):
        return {'ahead_by': 0, 'commits': []}
    with _cache_lock:
        hit = _compare_cache.get((base.lower(), head.lower()))
    return hit[1] if hit else None


def registry_digest(client, image_key):
    """Digest of the tag in its registry (index digest for multi-arch)."""
    _, token_url, manifest_url = REGISTRY_IMAGES[image_key]
    token = client.get(token_url).json().get('token')
    r = client.head(manifest_url, headers={
        'Authorization': f'Bearer {token}', 'Accept': MANIFEST_ACCEPT})
    r.raise_for_status()
    return r.headers.get('docker-content-digest')


def fetch_upstream(force=False):
    """Latest tproxy-server commit, pin->head commits and registry digests.

    Cached for UPSTREAM_TTL; on errors keeps the previous data and records the
    error, so a network hiccup never blanks the UI."""
    with _cache_lock:
        cached = _upstream_cache['data']
        fresh = time.time() - _upstream_cache['checked_at'] < UPSTREAM_TTL
    if cached and fresh and not force:
        return cached

    pin = pinned_ref()
    data = dict(cached or {})
    data['pinned_ref'] = pin
    errors = []
    with httpx.Client(timeout=15.0, follow_redirects=True) as client:
        try:
            head = _github_get(client, f'/repos/{TPROXY_REPO}/commits/{TPROXY_BRANCH}')
            data['head'] = _commit_brief(head)
            data['pin_to_head'] = compare_commits(pin, head['sha'], client)
        except Exception as e:
            errors.append(f'github: {e}')
        digests = dict(data.get('digests') or {})
        for key in REGISTRY_IMAGES:
            try:
                digests[key] = registry_digest(client, key)
            except Exception as e:
                errors.append(f'{key}: {e}')
        data['digests'] = digests
    data['errors'] = errors
    data['checked_at'] = datetime.now(timezone.utc).isoformat()
    if errors:
        logger.warning("webproxy upstream check: %s", '; '.join(errors))
    with _cache_lock:
        _upstream_cache['data'] = data
        _upstream_cache['checked_at'] = time.time()
    return data


def cached_upstream():
    with _cache_lock:
        return _upstream_cache['data']


def _digest_of(repo_digests, image):
    """Pick the sha256 from RepoDigests entries like 'caddy@sha256:..'."""
    repo = image.rsplit(':', 1)[0]
    # registry-less path: telemt/telemt, library/caddy; mirrors keep it as a suffix
    path = repo.split('/', 1)[1] if '.' in repo.split('/')[0] else repo
    if '/' not in path:
        path = f'library/{path}'
    for entry in repo_digests or []:
        name, _, digest = entry.partition('@')
        if digest and (name in (repo, path) or name.endswith('/' + path)):
            return digest
    return None


def summarize(installed, upstream):
    """Status for one server's WEB proxy. No network, safe for page renders.

    installed: {'relay_ref', 'backend_digests', 'caddy_digests', 'checked_at'}
    """
    installed = installed or {}
    upstream = upstream or {}
    pin = pinned_ref()
    relay_ref = installed.get('relay_ref')
    digests = upstream.get('digests') or {}

    relay = {
        'installed': relay_ref,
        'pinned': pin,
        'update': bool(relay_ref and pin and not same_ref(relay_ref, pin)),
        'unknown': not relay_ref,
    }
    behind = cached_compare(relay_ref, pin) if relay['update'] else None
    if behind and not behind['ahead_by']:
        relay['update'] = False   # server runs a newer commit than the pin: no downgrade
    relay['behind_by'] = behind['ahead_by'] if behind else None
    relay['commits'] = behind['commits'] if behind else []
    images = {}
    for key, (image, _, _) in REGISTRY_IMAGES.items():
        have = _digest_of(installed.get(f'{key}_digests'), image)
        latest = digests.get(key)
        images[key] = {
            'image': image,
            'installed': have,
            'latest': latest,
            'update': bool(have and latest and have != latest),
        }

    head = upstream.get('head') or {}
    pin_to_head = upstream.get('pin_to_head') or {}
    return {
        'relay': relay,
        'images': images,
        'update': relay['update'] or any(i['update'] for i in images.values()),
        'upstream': {
            'head': head,
            'ahead_by': pin_to_head.get('ahead_by', 0) if head else 0,
            'commits': pin_to_head.get('commits', []),
            'checked_at': upstream.get('checked_at'),
            'errors': upstream.get('errors', []),
        },
        'checked_at': installed.get('checked_at'),
    }
