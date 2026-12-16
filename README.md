# Life360 for Omarchy

Shows your Life360 circle in the Omarchy bar: where everyone is, what they are doing and how much battery they have left, in plain text. It also notifies you when someone arrives at a place or leaves it.

> **This uses an unofficial API.** Life360 doesn't offer a public one, and this project is not affiliated with or endorsed by Life360. It can stop working at any time, and using it may go against Life360's terms of service. Use it at your own risk, and only with circles you belong to.

## Features

- **A list of people, not a map.** Click the bar icon to see each person's photo, name, battery and status:

  | Situation | What it shows |
  |---|---|
  | At a saved place | `Home · since 14:32` |
  | Anywhere else | `12 Example St · since 14:32` |
  | Driving | `driving · 42 km/h · Example Ave` |
  | Phone offline | `no connection · Home` (last known place) |
  | Phone quiet for 30 minutes or more | an extra line, `last seen 40 min ago` |
  | Data missing, and Life360 reports a problem on the phone | the problem, such as `location is off on the phone` |

- **Notifications** when someone arrives, leaves, finishes a drive, or drops to 15% battery, with their photo. Each can be turned off.
- **Recent activity:** the last five arrivals, departures and finished drives.
- **A switch to stop everything.** "Automatic updates" in the popup turns the background service off and on, and the choice survives a reboot.
- **Gentle on the API.** It polls every two minutes, less often on battery, and backs off when Life360 asks it to.
- **Follows Omarchy:** theme colors, fonts and language (English and Brazilian Portuguese).

## How it works

There are two parts:

- **`life360d`**, a small Python service that polls Life360 and writes `~/.local/state/life360/state.json`. It also keeps a copy of each profile picture there, for the list and the notifications, unless you [turn that off](#service). It runs as a systemd user service.
- **The bar widget**, which only reads those files. It downloads a profile picture itself only when there is no saved copy, while the popup is open.

## Requirements

- Omarchy with the Quickshell-based shell and the `omarchy plugin` commands.
- Python 3 (no extra packages) and systemd.
- A Life360 account.

## Install

### 1. Add the plugin

```sh
omarchy plugin add https://github.com/gusmezomo/omarchy-life360.git --enable
```

> Plugins run unsandboxed inside the Omarchy shell. As with any plugin, read the code before you install it.

### 2. Get your token

The service signs in with the token your browser already uses:

1. Sign in at [life360.com](https://www.life360.com) and open the browser's developer tools (`F12`) on the **Network** tab.
2. Reload the page and select a request to the Life360 API.
3. Under **Request Headers**, copy the value of `Authorization`. The `Bearer ` prefix can stay.

**Treat the token like a password.** Anyone who has it can see where your circle is.

### 3. Save it

This asks for the token without showing it or leaving it in your shell history:

```bash
install -d -m 700 ~/.config/life360
read -rsp "Token: " T && echo
(umask 077; T="$T" python3 -c '
import json, os
print(json.dumps({"token": os.environ["T"]}, indent=2))' \
  > ~/.config/life360/config.json); unset T
```

### 4. Start the service

```sh
cd ~/.config/omarchy/plugins/gusmezomo.life360
daemon/life360d.py --check    # prints OK and your circles
daemon/install.sh
```

## Use

| Action | How |
|---|---|
| Open or close the list | left-click the icon |
| Update now | middle-click the icon, or **Refresh** in the popup |
| Stop or resume updates | the **Automatic updates** switch in the popup |

A refresh is accepted 30 seconds after the last update. Until then the button is dimmed, so repeated clicks don't get you blocked.

The icon turns red when the token has expired or there is no data, and fades when the data is old, Life360 asked for a pause, or updates are off.

To open the list with a key, add this to `~/.config/hypr/bindings.lua`, with a combination that is free:

```lua
o.bind("SUPER + CTRL + M", "Life360", "omarchy-shell gusmezomo.life360 toggle")
```

## Configure

### Notifications

```sh
omarchy bar set gusmezomo.life360 notifyArrive false --json
```

| Key | Default | Meaning |
|---|---|---|
| `notifyArrive` | `true` | Notify when someone arrives at a place |
| `notifyLeave` | `true` | Notify when someone leaves a place |
| `notifyDriveEnd` | `true` | Notify when someone finishes a drive, with the street |
| `notifyLowBattery` | `true` | Notify when a battery drops to 15% |

The end of a drive is noticed a few minutes late, to tell it from a stop at a traffic light. At a saved place you get the arrival instead, and a very short drive can go unnoticed.

Keep the `--json`: without it, `false` is saved as text and the notification stays on.

### Service

These go in `~/.config/life360/config.json`. Apply changes with `systemctl --user restart life360d`.

| Key | Default | Meaning |
|---|---|---|
| `token` | | Your Life360 token. The `LIFE360_TOKEN` environment variable takes priority. |
| `interval` | `120` | Seconds between updates, at least 30 |
| `batteryFactor` | `2` | Multiplies the interval while the laptop is on battery |
| `structureRefreshHours` | `6` | How often to refresh the list of circles and places |
| `circles` | all | Circles to show, by name or id, such as `["Family"]` |
| `notificationPhotos` | `true` | Save the profile pictures, to show them in notifications and open the list faster. With `false`, the service deletes the saved ones, notifications have no photo, and the list downloads the pictures each time it needs them. |

For example, to get notifications without photos:

```json
{
  "token": "...",
  "notificationPhotos": false
}
```

A short interval makes it more likely that Life360 blocks you for a while.

## Privacy

- The token stays in `~/.config/life360/config.json`, and is sent only to Life360. It is never written to the log.
- The state file holds your circle's current locations and the last 50 of those events. Only your user can read it.
- Profile pictures are downloaded from the address Life360 gives, without your token, and kept beside the state file.
- Nothing is sent anywhere else.

## Update

```sh
omarchy plugin update gusmezomo.life360
~/.config/omarchy/plugins/gusmezomo.life360/daemon/install.sh
omarchy restart shell
```

`install.sh` also restarts the service, and turns it back on if you had switched it off.

## Remove

Remove the service first, while its files are still there:

```sh
~/.config/omarchy/plugins/gusmezomo.life360/daemon/install.sh --uninstall
omarchy plugin remove gusmezomo.life360
```

Your token and the saved locations are kept. To delete them too:

```sh
rm -r ~/.config/life360 ~/.local/state/life360
```

## Troubleshooting

**See what the service is doing:**

```sh
systemctl --user status life360d
journalctl --user -u life360d -f
```

**"Token expired".** Get a new token, save it again (steps 2 and 3) and run `systemctl --user restart life360d`.

**Someone's battery doesn't show.** Their phone isn't reporting it to Life360 at the moment, and it often comes back by itself. If Life360 reports a problem on the phone, the line under their status shows it.

**"Life360 asked for a pause".** Too many requests. The service waits 10 to 30 minutes and then polls more slowly for an hour, by itself. Avoid running `--check` meanwhile, since it doesn't wait and can prolong the block.

**The popup says the service is not running, but it is.** The service always writes to `~/.local/state`. If `XDG_STATE_HOME` points somewhere else, the widget looks in the wrong place.

**I changed the `.qml` and nothing happened.** The shell can keep the old version cached. Run `omarchy restart shell`.

## Development

```
├── manifest.json            # plugin manifest
├── BarWidget.qml            # bar icon and popup
├── Logic.js                 # parsing, texts and which events to notify
├── i18n/                    # translations (en, pt-BR)
├── daemon/
│   ├── life360d.py          # polling service
│   ├── life360d.service     # systemd unit template
│   └── install.sh           # installs or removes the service
└── tests/
```

The tests use no network and no real account:

```sh
node tests/logic.test.js
python3 -m unittest discover -s tests
```

To work from a clone elsewhere, symlink it into the plugins folder:

```sh
ln -s ~/path/to/omarchy-life360 ~/.config/omarchy/plugins/gusmezomo.life360
omarchy-shell shell rescanPlugins
omarchy plugin enable gusmezomo.life360
```

## Credits

The endpoints, headers and rate-limit handling follow [ioBroker.life360ng](https://github.com/inventwo/ioBroker.life360ng) (MIT), by skvarel.

## License

[MIT](LICENSE)
