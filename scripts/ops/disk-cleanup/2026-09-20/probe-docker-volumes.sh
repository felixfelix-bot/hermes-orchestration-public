#!/bin/bash
# Read-only inspection of the 6 dangling anonymous docker volumes on CobradorWave.
# Task t_69a82434. No deletions here.
set -u
VOLS="759e9a62df9f729d29aed869b0f36381a3f3abbba6e8c85baeea35fb8b9513dc
a8f959dea0f54dbc756779a20a698595d6122b4673c1187707f069f3f5fe72a6
aa15e0dcb284202b386d8f6fd6ec8b80081b486f820ec80ce9644dda19d11cdb
ac723a151aea5c69369b3e20cf206d46022cd82f822057addb049a9733e15c4a
ce42b27cbd95ee405238b82d7bff7e98e28afa87e568a4355a3f6e46116efc89
ff5d3d204d306455a8f5bb0b59326a6a3a8efe4470be093157bcb0a4287d2967"
for v in $VOLS; do
  echo "=================== VOLUME $v"
  docker run --rm --entrypoint sh -v "$v":/v:ro redis:7-alpine -c 'ls -la /v 2>&1 | head -25; echo "--- top dirs by size ---"; du -sh /v/* 2>/dev/null | sort -rh | head -10' 2>&1
done
