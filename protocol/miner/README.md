# NOET miner

Mine NOET with an NVIDIA GPU. Each block is produced by running a pinned
language model (Qwen3-0.6B, and Qwen3-14B from block 3,500) on a research prompt; the proof of that inference,
plus a time-lock (VDF), is checked by the network's verifier. Block rewards are
paid by consensus directly to your own address.

## What you need

- An NVIDIA GPU with 8 GB or more of memory, and from block 3,500 at least
  34 GiB (see below). Validated against the network verifier on RTX A5000
  and A40 (compute capability 8.6) and RTX 6000 Ada (8.9,
  `protocol/validation/cloud-start-20261024.json`). Other architectures (8.0,
  9.0, 12.0) are built but not yet validated.
- NVIDIA driver 570 or newer.
- A NOET address starting with `noet1`. Create one in
  [Companion](https://www.noet.network/#wallet/app), the NOET wallet.

## Get the miner

You need git and Python 3.10 or newer.

```sh
git clone https://github.com/noetnetwork/noetnetwork noet && cd noet
python3 protocol/bootstrap.py --engines            # pinned engine and node sources, about 1.4 GB
python3 protocol/miner/prepare.py --out noet-miner  # the build context below
```

## Run with Docker (recommended)

```sh
docker build -t noet-miner noet-miner
docker run --rm --gpus all noet-miner --address noet1... --check    # GPU, driver, model, gateway
docker run --gpus all --restart unless-stopped -v noet-mining:/work noet-miner --address noet1...
```

`--check` tests the GPU (driver 570 or newer, a supported architecture, 6 GiB
of memory), the engine, the model checksum, free disk and the gateway, and
prints a `Fix:` line under each failure. It leases no work. While mining, the miner
waits out gateway outages with growing pauses (up to five minutes) and stops
cleanly on Ctrl-C or `docker stop`.

`--address` (and `NOET_ADDRESS`) also takes several addresses separated by
commas, `noet1aaa...,noet1bbb...`: each attempt pays the next one in turn.
End an address in `:N` (a whole number from 1 to 1000) to weigh it:
`noet1aaa...:3,noet1bbb...` pays the first about three times as often, each
attempt picking an address at random by weight.

The build compiles the engine for current GPU architectures and rebuilds the
model file from the pinned Hugging Face revision. It fails if the result
differs by a single byte from the pinned SHA-256
`8fa11f4d815167c4f6e3c91b25aebde25d8346a8f11228e744016592532b0700`.

To build on GitHub instead (an x86 runner compiles CUDA without a GPU), run
the "NOET miner image" workflow from the public repository's Actions tab
(`protocol/ci/miner-image.yml`); it pushes to `ghcr.io/<owner>/noet-miner`
only when asked. That image carries Qwen3-0.6B. Run it with `-e NOET_14B=1`
and it builds Qwen3-14B into the `/work` volume on its first start (a 31 GB
download and about 90 GB of free disk on the volume while it converts), then
mines across block 3,500.

## Run without Docker

On Ubuntu 22.04 or 24.04 with the CUDA toolkit 12.4+:

```sh
cd noet-miner
sudo ./setup.sh          # build tools (once)
./setup.sh --build       # engine for your GPU, VDF binding, model
./mine.sh noet1... --check
./mine.sh noet1...
```

## Rented GPUs (Vast.ai, Runpod and similar)

These hosts run your container but cannot build Docker images, so the miner
is built on the machine itself by `cloud-start.sh`:

1. Rent a single-GPU instance with the image
   `nvidia/cuda:12.8.1-devel-ubuntu24.04`, 150 GB of disk and a driver for
   CUDA 12.8 or newer (570+).
2. Set `NOET_ADDRESS=noet1...` in the instance environment and use
   `cloud-start.sh` as its on-start script.
3. Follow the first build with `tail -f /root/noet.log`. Later starts skip
   the finished steps and go straight to mining. On a 128-CPU Runpod host the
   first build took 6 minutes with `NOET_14B=0` and 12 minutes with
   Qwen3-14B, whose 29.6 GB download depends on the host's network. It has not
   yet been run on Vast.ai itself.

With the Vast.ai command line:

```sh
vastai search offers 'num_gpus=1 gpu_ram>=46 compute_cap>=800 cuda_vers>=12.8 disk_space>=150 reliability>0.98 rentable=true' -o 'dph'
vastai create instance <offer id> --image nvidia/cuda:12.8.1-devel-ubuntu24.04 --disk 150 --ssh --direct \
  --env '-e NOET_ADDRESS=noet1...' --onstart protocol/miner/cloud-start.sh
```

Templates with these settings: `templates/runpod.json` (the body for
Runpod's `POST /v1/templates`) and `templates/vast.md`.

Each miner uses one GPU. `NOET_GPUS=all` starts one per GPU (`--gpu n`, with
its own work folder). The gateway allows each IPv4 address 360 work leases an
hour, and GPUs and instances on the same machine share its address: run at
most two miners there before block 3,500 and three after.

## Watching your miner

```sh
./mine.sh noet1... --dashboard 127.0.0.1:8090 --notify https://ntfy.sh/<your topic>
```

- `--dashboard` serves a status page on this machine: blocks found, attempts
  by outcome, the latest attempts and events, and GPU temperature, use,
  memory and power. It answers only requests addressed to this machine. With
  Docker, add `-p 127.0.0.1:8090:8090` and `--dashboard 0.0.0.0:8090`; on a
  rented GPU, use `ssh -L 8090:127.0.0.1:8090`.
- `--notify` posts a JSON message (`text` and `content`, which Slack, Discord
  and ntfy show as is) when a block is found, the verifier rejects one, five
  attempts in a row fail (and again when mining recovers), or a model switch
  is near or reached.
- `--gpu n` pins the miner to one GPU by its `nvidia-smi` index.
- An attempt whose proof producer fails is reported as `producer-error`, with
  the last line of its log, not as an ordinary miss (`no-eligible-proof`).
  When the GPU cannot run the model (CUDA does not start, which some rented
  hosts do even though `nvidia-smi` shows the card), the note says so: move to
  another machine, this one cannot mine.

The miner tells the gateway its version in its User-Agent. The gateway
publishes only how many miners ran each version in the last day
(`minerVersions` in `/mining/info`), never per address. `--no-version`
leaves the version out.

## Model switch to Qwen3-14B

NOET Mainnet moves from Qwen3-0.6B to Qwen3-14B at block 3,500
(`protocol/design/MODEL-SWITCH.md`). From that block, mining needs:

- a GPU with at least 34 GiB of memory: a 48 GB card (A40, RTX A6000, L40S) or
  an 80 GB card. 24 GB cards cannot run the 14B model.
- the Qwen3-14B model file (29.6 GB, SHA-256
  `b4ac198af720a0d4359a084f162f75553a1050e82869c96e583d3104f599dbe9`), built
  from the pinned Hugging Face revision like the 0.6B file. The conversion
  needs about 90 GB of free disk.

```sh
./convert.sh . models qwen3-14b                       # without Docker
docker build --build-arg WITH_14B=1 -t noet-miner .   # with Docker
```

With both model files the miner switches at block 3,500 by itself. With only
the 0.6B file it warns from about two days before (a `switch-ahead` line in
its log), then stops at the switch and says what to do. Miners released before the
switch was set stop when the node upgrade lists Qwen3-14B; update them first.

## What happens

1. The miner asks the gateway for work, giving your address. The node builds a
   block template whose reward output pays that address.
2. Your GPU runs the model and the VDF and searches for a proof below the
   network target. An attempt takes 20 to 30 seconds with Qwen3-0.6B (RTX
   A5000, RTX 6000 Ada) and about 40 seconds with Qwen3-14B (RTX 6000 Ada,
   timed on copied jobs).
3. A winning proof is submitted. The node runs its quick checks, then the
   network verifier replays the inference before the block is final.
4. Rewards mature after 100 blocks and appear in your wallet.

While another miner's block awaits its verdict (about 1.5 minutes with
Qwen3-0.6B, about 4 with Qwen3-14B), work on the old tip could only go stale,
so the miner waits (`waiting-for-verdict`) and starts again on the new block.
Each attempt line carries a `note` that says in plain words what happened.

Each attempt is recorded in the work directory (`attempt-*/result.json`).
The miner never retries a rejected proof with a different seed or target.

## Limits

The gateway allows 360 work leases (one per attempt) and 120 submissions per
hour per address range, and up to 8 open leases at a time. One GPU makes about
150 attempts an hour, so it never waits on these limits.

## Security

The miner holds no keys and needs no wallet password; it only knows your
public address. It connects only to the gateway you choose, over HTTPS, and
checks the network's genesis and model before working.
