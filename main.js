myspoti.provide('download-source', function (track) {
  if (!track || !track.uri || track.uri.indexOf('spotify:episode:') !== 0) return null;

  var episodeId = track.uri.split(':')[2];
  if (!episodeId) return null;

  var spotifyUrl = 'https://open.spotify.com/episode/' + episodeId;

  // 1. Episode title via Spotify oEmbed
  var oembed = myspoti.http.get('https://open.spotify.com/oembed?url=' + myspoti.query({ url: spotifyUrl }));
  if (!oembed.ok) return null;
  var title = oembed.json().title;
  if (!title) return null;

  // 2. Find feed via iTunes Search API
  var itunes = myspoti.http.get(
    'https://itunes.apple.com/search?media=podcast&entity=podcastEpisode&limit=5&term=' +
    myspoti.query({ term: title })
  );
  if (!itunes.ok) return null;
  var results = itunes.json().results || [];

  for (var i = 0; i < results.length; i++) {
    var item = results[i];
    if (!item.feedUrl) continue;

    // 3. Fetch RSS feed and locate the enclosure
    var feed = myspoti.http.get(item.feedUrl);
    if (!feed.ok) continue;

    var enclosureUrl = findEnclosure(feed.body, title);
    if (!enclosureUrl) continue;

    return {
      files: [{
        url: enclosureUrl,
        format: 'mp3',
        provider: 'RSS feed',
        headers: { 'User-Agent': 'Myspoti-Extension/1' }
      }]
    };
  }

  return null;
});

function findEnclosure(xml, title) {
  var items = xml.split(/<item[\s>]/i).slice(1);
  var want = normalize(title);

  for (var i = 0; i < items.length; i++) {
    var block = items[i];
    var tMatch = block.match(/<title[^>]*>([\s\S]*?)<\/title>/i);
    var t = tMatch ? stripTags(tMatch[1]) : '';

    var encMatch = block.match(/<enclosure[^>]*url=["']([^"']+)["'][^>]*>/i);
    if (!encMatch) continue;

    var typeMatch = block.match(/<enclosure[^>]*type=["']([^"']+)["'][^>]*>/i);
    var type = typeMatch ? typeMatch[1] : '';
    if (type && type.indexOf('audio') === -1) continue;

    if (normalize(t) === want) return encMatch[1];
  }

  // fallback: first audio enclosure
  for (var j = 0; j < items.length; j++) {
    var enc = items[j].match(/<enclosure[^>]*url=["']([^"']+)["'][^>]*>/i);
    if (enc) return enc[1];
  }
  return null;
}

function stripTags(s) {
  return String(s || '').replace(/<[^>]+>/g, '')
    .replace(/&amp;/g, '&').replace(/&#039;/g, "'").replace(/&quot;/g, '"');
}

function normalize(s) {
  return String(s || '').toLowerCase().replace(/[^a-z0-9]+/g, '');
}
