# Template bridge: unRAID XML ⇄ MOS JSON

Converts Docker templates in both directions, so a container stays editable in the web UI of whichever machine runs it. One Python file, standard library only.

| Machine | Where its templates live |
|---|---|
| unRAID | `/boot/config/plugins/dockerMan/templates-user/my-<Name>.xml` |
| MOS | `/boot/config/system/docker/templates/<Name>.json` |

No Python on the machine? Run it in a container from the folder that holds `template_bridge.py`:

```sh
docker run --rm -v "$PWD:/work" -w /work python:3-alpine python template_bridge.py --help
```

## unRAID to MOS

```sh
python3 template_bridge.py to-mos my-RomM.xml -o out \
  --map machines.json --from unraid-1 --to mos-1

export MOS_TOKEN=...   # admin API token created in MOS
python3 template_bridge.py push out/RomM.json --url http://mos-host
```

`push` calls the same MOS API that the web UI uses. MOS saves the template under `/boot` and creates the container, so there is no need to edit files on `/boot` by hand, which the MOS docs advise against. An existing container is refused unless you add `--replace`, which recreates it.

`push` may start the container right away. Stop the copy on the other machine first if both use the same data, IP address or device.

## MOS to unRAID

```sh
python3 template_bridge.py to-unraid RomM.json -o out \
  --map machines.json --from mos-1 --to unraid-1
```

Copy `out/my-RomM.xml` to the unRAID folder above. It then shows up under **Docker > Add Container > Template**.

Create the container there with **Apply**, not with `docker run`. dockerMan recognises a container as its own by the label `net.unraid.docker.managed=dockerman`, and adds that label plus the `webui` and `icon` labels when it creates one from a template. It then finds the template again by container name and image, so do not rename either by hand. The bridge fills `<Name>`, `<Repository>`, `<WebUI>` and `<Icon>`, and removes copies of those three labels that would override dockerMan's.

## Options

- `--map`, `--from`, `--to`: translate paths, networks and devices between machines. Copy `machines.example.json` and give the same key (`appdata`, `media`...) the local value on each machine. The longest matching path wins. Anything under `/mnt` that is not in the map is kept and reported.
- `--name`: use this container name. Both machines need the same name for failover. unRAID removes spaces from names, and so does this tool.
- `--scrub`: empty the masked values. **Use it before committing to a public repository.** Installed templates contain real passwords, and secrets in unmasked fields or extra parameters are not detected.
- `--force`: update a file that already exists. The old file is kept as `.bak`, and fields the other format cannot hold (`TemplateURL`, `gpus`, `no_autoupdate`...) are carried over from it.

## What does not convert

Every loss is printed as a `!` line.

- unRAID extra networks and Tailscale settings have no MOS field.
- MOS `gpus` has no unRAID field. NVIDIA settings in unRAID's Extra Parameters are copied as is.
- unRAID MAC address and memory limit become extra parameters.
- unRAID passes `TZ` to every container by itself; add a `TZ` variable if MOS needs one.
- Restart policy is not added or removed.

## Tests

```sh
python3 -m unittest discover -s bridge/tests
```
