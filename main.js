'use strict';

var BACKEND_URL = 'https://melzo-podcasts-downloader.onrender.com';

function hasFeature(name) {
  return !!(myspoti.features && myspoti.features.indexOf(name) >= 0);
}

function outcome(name, detail) {
  if (!hasFeature('results')) return null;
  var out = { outcome: name };
  if (detail) out.detail = String(detail).slice(0, 120);
  return out;
}

function extractEpisodeId(track) {
  if (!track) return null;

  var candidates = [];
  if (track.uri) candidates.push(String(track.uri));
  if (track.id) candidates.push(String(track.id));
  if (track.url) candidates.push(String(track.url));

  for (var i = 0; i < candidates.length; i++) {
    var s = candidates[i];

    var m = s.match(/spotify:episode:([A-Za-z0-9]{22})/);
    if (m) return m[1];

    m = s.match(/\/episode\/([A-Za-z0-9]{22})/);
    if (m) return m[1];

    if (/^[A-Za-z0-9]{22}$/.test(s)) return s;
  }

  return null;
}

function resolveEpisode(track, timeoutMs) {
  var epId = extractEpisodeId(track);
  if (!epId) return { error: 'not-episode' };

  try {
    var r = myspoti.http.get(
      BACKEND_URL + '/api/spotify/episode?id=' + encodeURIComponent(epId),
      { timeout: timeoutMs || 14000 }
    );

    if (!r.ok) {
      if (r.status === 401) {
        return { error: 'sign-in', detail: 'Update SPOTIFY_SP_DC in Render Environment' };
      }
      if (r.status === 429) {
        return { error: 'rate-limited', detail: 'Spotify rate limit reached' };
      }
      if (r.status >= 500) {
        return { error: 'server-down', detail: 'Render backend returned ' + r.status };
      }
      var body = null;
      try { body = r.json(); } catch (e) {}
      return { error: 'http', detail: (body && body.detail) || ('HTTP ' + r.status) };
    }

    var data = r.json();
    if (!data) return { error: 'bad-json' };
    return { data: data };
  } catch (e) {
    return { error: 'network', detail: String(e) };
  }
}

function pickMime(format) {
  if (format === 'm4a') return 'audio/mp4';
  if (format === 'mp3') return 'audio/mpeg';
  return 'audio/mpeg';
}

// ------------------------------------------------------------
// Download hook
// ------------------------------------------------------------
myspoti.provide('download-source', function (track) {
  var res = resolveEpisode(track, 28000);

  if (res.error) {
    if (res.error === 'not-episode') return null;
    if (res.error === 'sign-in') return outcome('sign-in', res.detail);
    if (res.error === 'rate-limited') return outcome('rate-limited', res.detail);
    if (res.error === 'server-down') return outcome('server-down', res.detail);
    if (res.error === 'network') return outcome('network', res.detail);
    return null;
  }

  var data = res.data;
  if (!data || !data.files || !data.files.length) return null;

  var files = [];
  for (var i = 0; i < data.files.length; i++) {
    var f = data.files[i];
    if (!f || !f.url) continue;

    var fmt = String(f.format || 'm4a').toLowerCase();
    if (fmt !== 'm4a' && fmt !== 'mp3') fmt = 'm4a';

    var entry = {
      url: f.url,
      format: fmt,
      provider: f.provider || 'Spotify Exclusive'
    };
    if (f.bitrate) entry.bitrate = f.bitrate;
    files.push(entry);
  }

  if (!files.length) return null;
  return { files: files };
});

// ------------------------------------------------------------
// Audio playback hook
// ------------------------------------------------------------
myspoti.provide('audio-source', function (track) {
  var res = resolveEpisode(track, 14000);

  if (res.error) {
    if (res.error === 'not-episode') return null;
    if (res.error === 'sign-in') return outcome('sign-in', res.detail);
    if (res.error === 'rate-limited') return outcome('rate-limited', res.detail);
    if (res.error === 'server-down') return outcome('server-down', res.detail);
    if (res.error === 'network') return outcome('network', res.detail);
    return null;
  }

  var data = res.data;
  if (!data) return null;

  var q = null;
  if (data.qualities && data.qualities.length) {
    q = data.qualities[0];
  } else if (data.files && data.files.length) {
    q = data.files[0];
  }

  if (!q) return null;

  var streamUrl = q.stream_url || q.url;
  if (!streamUrl) return null;

  var fmt = String(q.format || 'm4a').toLowerCase();
  if (fmt !== 'm4a' && fmt !== 'mp3') fmt = 'm4a';

  var answer = {
    url: streamUrl,
    mimeType: pickMime(fmt),
    codec: fmt === 'm4a' ? 'aac' : 'mp3',
    expiresInMs: 600000,
    source: 'Spotify · ' + (q.label || fmt.toUpperCase())
  };

  if (data.duration) answer.durationMs = data.duration * 1000;

  return answer;
});

// ------------------------------------------------------------
// Status probe
// ------------------------------------------------------------
myspoti.provide('status', function () {
  try {
    var r = myspoti.http.get(BACKEND_URL + '/health', { timeout: 4000 });
    if (r.status === 200) return { live: true };
    return { live: false, detail: 'Backend status ' + r.status };
  } catch (e) {
    return { live: false, detail: 'Backend unreachable' };
  }
});