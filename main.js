// Spotify podcast episodes from their public RSS feeds.
// No Spotify login, no DRM: the episode is matched to the podcast's own feed, and the
// audio enclosure from that feed is what Melzo downloads.
//
// The Spotify pages are only a best-effort source for the episode title: Melzo refuses
// every spotify.com host whatever the manifest says, so those calls are wrapped and the
// title Melzo already passes in `track.title` is used when they cannot answer.

myspoti.provide('download-source', function (track) {
  if (!track || !track.uri) return null;

  var uri = String(track.uri);
  var episodeId = null;
  var showId = null;

  if (uri.indexOf('spotify:episode:') === 0) {
    episodeId = uri.split(':')[2];
  } else if (uri.indexOf('spotify:show:') === 0) {
    showId = uri.split(':')[2];
  } else if (uri.indexOf('open.spotify.com/episode/') !== -1) {
    episodeId = uri.split('/episode/')[1].split('?')[0];
  } else if (uri.indexOf('open.spotify.com/show/') !== -1) {
    showId = uri.split('/show/')[1].split('?')[0];
  }

  if (!episodeId && !showId) return null;

  // 1. Title, best effort (see the note at the top of the file)
  var title = null;

  if (episodeId) {
    try {
      var r = myspoti.http.get('https://open.spotify.com/embed/episode/' + episodeId, {
        headers: { 'User-Agent': 'Mozilla/5.0' },
        timeout: 6000
      });
      if (r.ok && r.body) {
        var m = r.body.match(/<meta[^>]+property=["']og:title["'][^>]+content=["']([^"']+)["']/i)
             || r.body.match(/<meta[^>]+content=["']([^"']+)["'][^>]+property=["']og:title["']/i);
        if (m && m[1]) {
          title = m[1].replace(/\s*\|\s*Spotify.*$/i, '').trim();
        }
        if (!title) {
          var nm = r.body.match(/<script[^>]+id=["']__NEXT_DATA__["'][^>]*>([\s\S]*?)<\/script>/i);
          if (nm) {
            var jm = nm[1].match(/"name"\s*:\s*"([^"]+)"/);
            if (jm) title = jm[1];
          }
        }
      }
    } catch (e) {}
  }

  if (!title && showId) {
    try {
      var r2 = myspoti.http.get('https://open.spotify.com/embed/show/' + showId, {
        headers: { 'User-Agent': 'Mozilla/5.0' },
        timeout: 6000
      });
      if (r2.ok && r2.body) {
        var m2 = r2.body.match(/<meta[^>]+property=["']og:title["'][^>]+content=["']([^"']+)["']/i);
        if (m2) title = m2[1].trim();
      }
    } catch (e2) {}
  }

  // What Melzo already knows is the reliable source.
  if (!title && track.title) title = track.title;
  if (!title) return null;

  // 2. Apple's podcast index: episode title -> feed
  var itRes;
  try {
    itRes = myspoti.http.get(
      'https://itunes.apple.com/search?media=podcast&entity=podcastEpisode&limit=5&term=' +
        encodeURIComponent(title),
      { timeout: 6000 }
    );
  } catch (e3) {
    return null;
  }
  if (!itRes || !itRes.ok) return null;
  var results = (itRes.json().results) || [];

  for (var i = 0; i < results.length; i++) {
    var item = results[i];
    if (!item.feedUrl) continue;

    // 3. The feed itself: find the enclosure for this episode
    var feed;
    try {
      feed = myspoti.http.get(item.feedUrl, { timeout: 8000 });
    } catch (e4) {
      continue;
    }
    if (!feed || !feed.ok || !feed.body) continue;

    var audio = findEnclosure(feed.body, title, track.durationMs);
    if (!audio) continue;

    return {
      files: [{
        url: audio.url,
        format: audio.format || 'mp3',
        provider: 'RSS Feed',
        headers: { 'User-Agent': 'Myspoti-Extension/1' }
      }]
    };
  }

  return null;
});

function findEnclosure(xml, title, durationMs) {
  var items = xml.split(/<item[\s>]/i).slice(1);
  var want = norm(title);
  var fallback = null;

  for (var i = 0; i < items.length; i++) {
    var block = items[i];
    var tMatch = block.match(/<title[^>]*>([\s\S]*?)<\/title>/i);
    var t = tMatch ? stripTags(tMatch[1]) : '';

    var encMatch = block.match(/<enclosure[^>]*url=["']([^"']+)["'][^>]*>/i);
    if (!encMatch) continue;

    var url = encMatch[1];
    var typeMatch = block.match(/<enclosure[^>]*type=["']([^"']+)["'][^>]*>/i);
    var type = typeMatch ? typeMatch[1].toLowerCase() : '';

    // Video enclosures are not what a podcast download is.
    if (type && type.indexOf('audio') === -1 && type.indexOf('octet-stream') === -1) continue;

    var fmt = 'mp3';
    if (type.indexOf('mp4') !== -1 || /\.m4a(\?|$)/i.test(url)) fmt = 'm4a';

    if (norm(t) === want) return { url: url, format: fmt };
    if (!fallback) fallback = { url: url, format: fmt };
  }

  return fallback;
}

function norm(s) {
  return String(s || '').toLowerCase().replace(/[^a-z0-9]+/g, '');
}

function stripTags(s) {
  return String(s || '').replace(/<[^>]+>/g, '')
    .replace(/&amp;/g, '&').replace(/&#039;/g, "'").replace(/&quot;/g, '"');
}
