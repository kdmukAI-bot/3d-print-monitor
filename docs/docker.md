# Running it in a container

The image holds the monitor and all its tools, with Python, the packages in
`requirements.txt`, and the live page's renderer already built. Nothing else needs
installing but Docker with Compose. It runs on x86-64 and 64-bit ARM.

## Setting it up

Make the three folders that the container shares with your computer, and the settings
file, from a copy of this repository:

```
mkdir -p ~/.config/3d-print-monitor ~/.local/share/3d-print-monitor ~/.cache/3d-print-monitor
cp config.example.toml ~/.config/3d-print-monitor/config.toml
```

Fill in `config.toml` as in the [README's setup](../README.md#setup). Keep the access
code's and Telegram's files in `~/.config/3d-print-monitor/`, since the container sees only
those three folders. `~` means the same place inside it, so the example's paths work as
they are.

In `compose.yaml`, set `user` to your own user and group (`id -u` and `id -g`). Then:

```
docker compose up -d
docker compose logs -f
```

If the image can't be pulled, Compose builds it from the repository.

## The AI review

The published image has no AI agent in it, so it runs with `--no-ai`. Then, until
[the checks without AI](checks.md) are on, it reports only printer errors and the start
and end of each print.

For the AI review, build the image with the Claude Code CLI in it: in `compose.yaml`, use
the three commented lines in place of the ones above them. For its login, run
`claude setup-token` on a computer with a browser and the CLI, and put the token it prints
in a file named `.env` beside `compose.yaml`, readable only by you:

```
CLAUDE_CODE_OAUTH_TOKEN=...
```

Then run `docker compose up -d --build`. To try it, take one look at the current still:

```
docker compose run --rm monitor monitor.py --once
```

## The live page

Under `[page]` in `config.toml`, set `host = "0.0.0.0"`: 127.0.0.1 would be the container
alone. Which addresses of your computer it is served on is set by `ports` in
`compose.yaml`, which starts with this computer only. Set `link` as well, because without
it the message as a print starts gives the container's name.

## The other tools

Any script runs in place of the monitor, with its options. For example, for
[the calibration](calibration.md):

```
docker compose run --rm monitor calibrate.py heights --go
```

Files elsewhere, such as a sliced job, need their folder shared too:

```
docker compose run --rm -v "$PWD:/work" monitor replay.py /work/job.gcode.3mf /work/RECORDING \
    --camera /home/monitor/.config/3d-print-monitor/camera.json
```

## Files

| File | What it is |
|---|---|
| `Dockerfile` | The image: by default without the AI agent, or with it (`--target with-claude`). |
| `compose.yaml` | Runs it, with its folders, the live page's port, and restarts. |
| `.github/workflows/container.yml` | Builds the image, and publishes it to ghcr.io. |
