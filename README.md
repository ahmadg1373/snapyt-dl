# snapyt-relay

Download helper that fetches 720p (H.264 + AAC) YouTube videos and hands them
to an internal relay over HTTPS.

This repository intentionally contains **no credentials**. The relay address and
token are supplied at run time through repository secrets, and the relay itself
decides which filenames are acceptable.

## Layout

```
batches/<name>.tsv    filename<TAB>youtube-url, one per line
runner_relay.py       downloader + relay client
.github/workflows/    manual workflow "batch"
```

## Running

Actions -> batch -> Run workflow, with:

- `batch`: e.g. `b22.tsv`
- `shards_json`: `[0,1,2]` (one runner per shard)
- `shards_total`: `3`

Required secrets: `RELAY_URL`, `RELAY_TOKEN` (optional: `YTDLP_PROXY`).
