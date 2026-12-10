"""Manual import of Reddit posts, for when the app can't read Reddit itself.

Reddit shut down its public RSS feeds and gates API access behind approval, so
a server can be blocked while the user's own logged-in browser still sees the
subreddit. The bookmarklet below runs on a subreddit listing in that browser,
collects each post's title and link, and copies them as JSON. The user pastes
that into the playlist's Import box, and ``parse_imported_posts`` turns it into
the same post shape ``reddit_service.fetch_posts`` returns, so the rest of a
sync (link resolution, Bandcamp, reconcile) runs unchanged.
"""

import json
from urllib.parse import quote, urlencode

# Most posts a single import accepts; a long-scrolled page stays well under it.
MAX_POSTS = 1000

# Readable source; bookmarklet_href() URL-encodes it into a javascript: link.
# Handles both new Reddit (<shreddit-post> elements) and old.reddit
# (div.thing rows, promoted ones skipped). Copies via a hidden textarea, which
# works on a plain click without clipboard permissions; if copying is refused it
# falls back to a prompt the user can copy from.
BOOKMARKLET_JS = """(function(){
var posts=[],seen={};
function add(url,title){
  if(!url)return;
  try{url=new URL(url,location.href).href;}catch(e){return;}
  if(seen[url])return;
  seen[url]=1;
  posts.push({url:url,title:(title||'').trim()});
}
document.querySelectorAll('shreddit-post').forEach(function(p){
  add(p.getAttribute('content-href'),p.getAttribute('post-title'));
});
document.querySelectorAll('div.thing.link:not(.promoted)').forEach(function(p){
  var a=p.querySelector('a.title');
  add(p.getAttribute('data-url'),a&&a.textContent);
});
if(!posts.length){
  alert('Subreddit Sounds: no posts found on this page. Open a subreddit listing, such as reddit.com/r/NAME/top/?t=week.');
  return;
}
var json=JSON.stringify(posts);
var t=document.createElement('textarea');
t.value=json;
t.style.position='fixed';
t.style.opacity='0';
document.body.appendChild(t);
t.select();
var ok=false;
try{ok=document.execCommand('copy');}catch(e){}
document.body.removeChild(t);
if(ok){
  alert('Subreddit Sounds: copied '+posts.length+' posts. Paste them into the playlist\\'s Import box.');
}else{
  prompt('Subreddit Sounds: copy these '+posts.length+' posts (Ctrl+C), then paste them into the Import box.',json);
}
})();"""


def listing_url(subreddit: str, sort: str = "top", timeframe: str = "week") -> str:
    """The subreddit listing a sync would read, for the user to open and import from.

    ``top`` takes the timeframe (``?t=week``); other sorts ignore it. A Reddit
    ``a+b`` multi is kept as-is, since Reddit shows it as one combined listing.
    """
    sort = sort if sort in ("top", "hot", "new", "rising") else "top"
    url = f"https://www.reddit.com/r/{quote(subreddit, safe='+_')}/{sort}/"
    if sort == "top" and timeframe:
        url += "?" + urlencode({"t": timeframe})
    return url


def bookmarklet_href() -> str:
    """The bookmarklet as a ``javascript:`` URL, ready for an <a href>."""
    compact = "".join(line.strip() for line in BOOKMARKLET_JS.splitlines())
    return "javascript:" + quote(compact, safe="(){}[];,:=!+'.&|/?*")


def parse_imported_posts(raw: str) -> list[dict]:
    """Turn the bookmarklet's JSON into ``[{"data": {"url", "title"}}, ...]``.

    Raises ValueError with a message fit to show the user when the paste is
    empty, isn't the bookmarklet's output, or holds no links.
    """
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("Paste the posts the bookmarklet copied first.")
    try:
        items = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError(
            "That doesn't look like the bookmarklet's output. Click the bookmarklet on a "
            "subreddit page, then paste here without editing."
        ) from None
    if not isinstance(items, list):
        raise ValueError("That doesn't look like the bookmarklet's output (expected a list of posts).")

    posts: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        title = item.get("title")
        title = title.strip() if isinstance(title, str) and title.strip() else "(no title)"
        posts.append({"data": {"url": url.strip(), "title": title}})
        if len(posts) >= MAX_POSTS:
            break
    if not posts:
        raise ValueError("No post links found in what you pasted.")
    return posts
