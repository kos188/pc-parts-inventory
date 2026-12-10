# PC Parts Inventory

A desktop app for keeping track of your PC hardware and the builds it goes into. It runs on Windows, macOS and Linux.

- Track every part: category, brand, model, serial number, condition, status, location, price and warranty.
- Group parts into **builds**: desktops, laptops, mini PCs, servers, NAS boxes or single-board computers like a Raspberry Pi. Each build page shows every part in it, the total cost, and which core parts its type still needs.
- Edit or delete builds straight from the **Builds** window (the **Builds…** button) or the **Builds** menu, without opening each build's page. Deleting a build keeps its parts in your inventory.
- Save a build as a `.pcbuild` file to share or archive it, and open other people's build files.
- **Scan This PC:** reads the CPU, motherboard, RAM sticks, graphics cards, drives and monitors of the computer it runs on, then shows every part for you to check before anything is saved (see below).
- **Scan Another Computer:** run one command or a small script on a Raspberry Pi, an Unraid server or any Linux machine, at its terminal or over SSH, and its hardware comes back to the app for the same review (see below).
- **Add from Listing:** copy a store page (Amazon, Newegg, eBay…) and paste it in; the app picks out the brand, model and specs for you to check (see below).
- Import and export your parts as CSV.
- **Sync builds between computers** (for example a desktop and a MacBook) through a small server you run in Docker or on Unraid.
- **Custom fields** for each kind of part, for example socket, cores and clock speeds for CPUs, PCIe or MXM for GPUs, DIMM or SODIMM and capacity for RAM, and capacity and form factor for drives. A set of common fields comes built in. Add your own under **Parts → Custom Fields…** (text, number with a unit, choice list, or size in MB/GB/TB). They show in a **Key Specs** column, and you can search them.
- **Choose what search looks in:** the button next to the search box picks the fields (name, brand, model, serial, location, build, notes, any custom field…). Every word you type has to match, so `am5 ddr5` narrows things down.
- **Autocomplete** while typing: the search box suggests names, brands, models, builds and field values, and the part form suggests values you've used before. Use ↑/↓ and Enter, or click.
- Light and dark mode (**View → Appearance**). By default it follows your system setting.
- Tables work like Excel: drag a column edge to resize it, or double-click the edge to fit the column to its contents. Widths are remembered.
- **Built-in updates:** the app checks GitHub once a day, and **Help → Check for Updates** checks on demand. **Update Now** downloads the new version, swaps it in and restarts the app.

## Getting the app

Download the newest version from the [Releases page](https://github.com/kos188/pc-parts-inventory/releases/latest).
After that, the app updates itself.

Every push also runs **Actions → Build apps**, and you can download test builds from that run's **Artifacts** section:

- `PC-Parts-Inventory-Windows`: a single portable `.exe`. It keeps `inventory.db` next to the exe.
- `PC-Parts-Inventory-macOS`: a zipped `.app` for every Mac, Intel and Apple Silicon (macOS 11 or newer, including
  older Intel Macs running a newer macOS through OpenCore Legacy Patcher). Data goes in `~/Library/Application Support/PC Parts Inventory`.
  The app isn't signed, so the first time you open it, right-click it and choose **Open**.
- `PC-Parts-Inventory-Linux-x86_64` / `-arm64`: a `.tar.gz` holding one program file. Data goes in `~/.local/share/pc-parts-inventory`.

### Linux

Download `PC-Parts-Inventory-Linux-x86_64.tar.gz` (or `-arm64` for ARM machines such as a Raspberry Pi 5), then:

```bash
mkdir -p ~/.local/bin
tar -xzf PC-Parts-Inventory-Linux-x86_64.tar.gz -C ~/.local/bin
~/.local/bin/PC-Parts-Inventory
```

In the app, **Help → Add to Applications Menu** puts it in your desktop's app launcher with its icon. It runs on
Ubuntu 22.04, Debian 12, Fedora 36 and newer (anything with glibc 2.35+), on X11 or Wayland. The app updates itself
in place, so keep it somewhere you can write to, such as `~/.local/bin`.

**Scan This PC** on Linux asks for your password (the system's own prompt) so it can read each RAM stick and the
board's serial number. Only `dmidecode` runs with admin rights. Cancel the prompt to scan without them.
Light/dark mode follows GNOME, KDE and most GTK desktops.

You can also run it from source: `pip install sv-ttk` (optional, for the Windows 11 look), then `python pc_inventory.py`.
On Linux, install Tk first (`sudo apt install python3-tk`, `sudo dnf install python3-tkinter`).

## Scanning a PC

**Parts → Scan This PC…** (or the **Scan This PC** button) reads this computer's hardware with tools the
operating system already has: PowerShell on Windows, `system_profiler` on macOS, `/sys`, `lsblk` and `lspci` on Linux. Nothing extra to install.

It finds the CPU (cores, threads, clock, socket), motherboard (model, chipset, serial), each RAM stick
(identical sticks are grouped, with one serial per stick), graphics cards (VRAM, card maker), drives
(capacity, NVMe/SATA/HDD, serial) and connected monitors. PSUs, cases and coolers can't be detected, so add those by hand.

Then a review window opens, and **nothing is saved until you've been through every part**:

- Each detail has a checkbox. Untick anything wrong or that you don't want saved, or fix the value.
- Choose **Add This Part** or **Skip** for each part. **Finish** works only once every part has one or the other.
- Parts whose serial number is already in your inventory are marked **Already have?** so you don't add them twice.
- Tick **Put the added parts in a new build** to file them under a build named after the computer. With sync
  turned on, that build goes to your server like any other.

**Scanning a PC that doesn't have your inventory**, for example a friend's PC or one you're about to sell: run the app
there and click **Save Scan File…** in the review window, or run it with `--scan`:

```
PC-Parts-Inventory.exe --scan "my-pc.pcscan"
```

That writes the scan and quits without touching any database. Back on your own computer, **File → Open Scan File…**
opens the same review window. `python pc_scan.py my-pc.pcscan` does the same from source.

On Linux, RAM stick details need admin rights: the app asks for your password. Without it you get the total memory only.

## Scanning another computer (Raspberry Pi, Unraid, any Linux over SSH)

**File → Scan Another Computer (Pi, Unraid, SSH)…** scans machines that don't run the app: Raspberry Pis, an
Unraid server, any Linux box. The scan goes through your sync server and opens in the same review window.

**One machine:** the window shows one command, with your sync token hidden (tick **Show** to see it). The token
comes from Sync Settings; paste a different one into the token box if you like. Paste it into the machine's terminal or an SSH session. It downloads the read-only scan script from your sync server,
runs it, and sends the results back. Keep the window open: the review opens as soon as the scan arrives.

**Several machines, or no `curl` on them:** click **Save Script…**. It saves `pcscan.sh` with your sync server and
token already filled in (keep it private: it holds the token). Its settings section at the top looks like this:

```bash
SYNC_URL="http://192.168.1.20:8765"   # your sync server: http://IP-or-name:port
SYNC_TOKEN="…"                        # the sync token
BUILD_TYPE=""    # desktop, laptop, mini-pc, server, nas, sbc (single-board computer, like a Raspberry Pi) or other.
                 # Leave it empty to detect it.
BUILD_NAME=""    # the build's name in the app. Empty: this machine's hostname.
```

Then run it on each machine. Copy it over, or send it straight from your own computer over SSH:

```bash
scp pcscan.sh user@host: && ssh user@host bash pcscan.sh
ssh user@host 'bash -s' < pcscan.sh                                      # without copying it
ssh user@host 'bash -s -- --type sbc --name "Living room Pi"' < pcscan.sh   # settings as options
```

Every setting can be given as an option instead: `--url`, `--token`, `--type`, `--name`, and `--print` to print the
scan instead of sending it (`bash pcscan.sh --print > scan.txt`, then **Open Scan File…** in the app; this is also
how to scan without a sync server). On PCs and servers, run it with `sudo` so each RAM stick and the serial
numbers can be read.

The scan window lists the scans on the server (the latest 50), with a ✓ for those already reviewed, so several
Pis can be scanned in one go and reviewed one by one with **Review Selected**.

**What it finds:**

- **Raspberry Pi and other ARM boards:** the board (model, revision and serial number), the chip (BCM2711 on a
  Pi 4 / 400, with its cores and clock speed), the soldered RAM (size and type), the SD card or eMMC (maker,
  size, serial), USB drives and connected monitors. Rockchip, Allwinner, Amlogic and other boards are read from the
  device tree the same way.
- **Unraid:** each drive is labelled with its slot (**Parity**, **Array disk 1**, **Cache pool**…), the USB boot flash
  holding your license is marked, and HBA / RAID cards and 10GbE+ network cards are listed as **Other** parts.
  NVIDIA cards get VRAM and serial number when the Nvidia driver plugin is installed.
- **Any Linux PC:** CPU, board, RAM sticks, graphics (VRAM on AMD and NVIDIA), drives and monitors.

The scan needs the sync server from version 1.4 (Docker tab → **Check for Updates**).

## Managing builds

Click **Builds…** in the toolbar (or **Builds → Manage Builds…**, Ctrl+Shift+B) for a list of every build with its
type, part count and total. Select one and **Open**, **Edit…** (name, type, description, notes), **Save Build
File…** or **Delete…**; double-click opens it, right-click shows the same choices and the Delete key deletes. The
**Builds** menu also has **Edit Build** and **Delete Build** submenus. Deleting a build asks first and keeps its
parts: they stay in your inventory as spares.

## Build types

Each build has a type: **Desktop**, **Laptop**, **Mini PC**, **Server**, **NAS**, **Single-board computer** or
**Other**. Set it with **Edit Build…** (or when making the build). The type decides which
core parts the build page checks for:

| Type | Core parts |
|---|---|
| Desktop, Server, NAS | CPU, CPU cooler, motherboard, RAM, storage, PSU, case |
| Laptop, Mini PC | CPU, RAM, storage |
| Single-board computer | the board, storage, PSU (a Raspberry Pi doesn't need a cooler or case to run) |
| Other | no check |

Scans fill the type in for you: from the chassis type on Windows and Linux, the model on a Mac, and the device tree
on a Raspberry Pi (Unraid servers start as **NAS**). Change it in the review window before you finish, or set
`BUILD_TYPE` in `pcscan.sh`. Build types sync between computers and are saved in `.pcbuild` files. Builds made
before types existed are desktops.

## Adding a part from a store listing

**Parts → Add from Listing…** reads a part from a listing you've copied in your browser. The app doesn't
download the page itself: stores like Amazon block automated requests and their terms forbid scraping.

1. On the listing, press **Ctrl+A** then **Ctrl+C** (**⌘A**, **⌘C** on a Mac) to copy the whole page.
   Copying just the title and the spec table works too.
2. In the app, click **Paste from Clipboard** (and paste the page address too, if you like), then **Read Listing**.
3. Check the part in the review window. Brand, model number, category and the specs that match your fields
   (capacity, DDR type, speed, socket, VRAM, wattage…) are filled in and ticked. RAM kits such as "32GB (2x16GB)"
   become quantity 2 of 16 GB. Everything else on the listing (series, colour, ASIN…) starts **unticked**, so only
   what you tick is saved. The store's price is offered but unticked, since it may not be what you paid.
4. Pick a build if it goes in one, then **Add This Part** and **Finish**.

If the model number is already in your inventory, the review warns you.

**Copy Specs bookmark (optional):** **Help → Copy Specs Bookmark…** gives you a browser bookmark. Clicked on a listing, it
copies only the title, the spec tables and the page's product data, which is cleaner than copying the whole page.
It runs in your own browser on the page you're already looking at.

## Syncing builds between computers

```
 Desktop app ─┐
              ├──►  sync server (Docker / Unraid)  ──►  /data/sync.db + /data/builds/*.pcbuild
 MacBook app ─┘
```

**What syncs:** every build, including its name, description, notes and the parts in it, with all their details, plus your custom field definitions. Syncing field definitions needs the server from version 1.2.0 or later, so on Unraid, apply the container update.
Spare parts that aren't in a build stay on each computer.

**How it behaves:**
- Each app syncs when it starts, a few seconds after you change something, and every minute. Press **F5** or click the sync status in the bottom-right corner to sync right away.
- If you change the same build on both computers before they sync, the most recent change wins.
- If you delete a build on one computer, the other computers delete it too. Its parts stay in your inventory as spares, the same as when you delete a build locally.
- If you take a part out of a build on one computer, it becomes a spare on the others.
- If a computer is offline, its changes wait and are sent at the next successful sync.
- If you already copied the same `inventory.db` to both computers, the first sync pairs up matching builds and parts by name rather than duplicating them.

### 1. Run the server

Choose a long random token first, for example `openssl rand -hex 24`.

**Unraid**

1. Go to **Docker → Add Container** and fill it in by hand, or copy
   [`server/unraid/pc-parts-inventory-sync.xml`](server/unraid/pc-parts-inventory-sync.xml) to
   `/boot/config/plugins/dockerMan/templates-user/my-pc-parts-sync.xml` on the flash drive and pick
   **pc-parts-sync** from the template list.
2. Use these settings:
   - Repository: `ghcr.io/kos188/pc-parts-inventory-sync:latest`
   - Port: `8765`
   - Path: `/data` → `/mnt/user/appdata/pc-parts-sync`
   - Variable: `SYNC_TOKEN` → your token
   - `PUID` 99 and `PGID` 100 are the Unraid defaults.
3. Click **Apply**. Open `http://<unraid-ip>:8765/` and log in with any username and your token as the password. You'll see your builds there once an app has synced.

> The image is built and published by the **Build apps** workflow when you push to `main`. Because this repository is private, the image starts out private too. Either make it public (GitHub → your profile → **Packages** → `pc-parts-inventory-sync` → **Package settings** → **Change visibility**; the image contains only the server code, never your data), or run `docker login ghcr.io` on the Unraid box with a token that has `read:packages`.

**Any machine with Docker**

```bash
cd server
# edit SYNC_TOKEN in docker-compose.yml, then:
docker compose up -d
```

**No Docker:** `SYNC_TOKEN=yourtoken python server/sync_server.py`. It uses only Python's standard library.

The server keeps everything in its data folder: `sync.db` and a `builds/` folder with one `.pcbuild` file per build. You can browse those files over the Unraid share or open them in the app with **File → Open Build File**. To back up, copy the folder.

### 2. Connect each app

On each computer, open **File → Sync Settings…** and enter:

- **Server address:** for example `http://192.168.1.20:8765` or `http://myserver:8765`.
- **Sync token:** the same token you gave the server.
- Tick **Sync automatically** and click **Test Connection**, then **Save**.

To sync while away from home, reach the server over a VPN such as Tailscale or WireGuard, or put it behind an HTTPS reverse proxy. Don't open the port directly to the internet.

### Updating the server

The `Sync server image` workflow publishes a new `:latest` image only when something in `server/` changes, so app-only releases don't trigger it.
Unraid compares the image on GitHub with the one it's running. On the **Docker** tab, click **Check for Updates**: the container then shows **update ready**, and **apply update** pulls the new image. Your data folder is kept.
To update automatically, install the **Auto Update Applications** plugin from Community Applications and turn it on for this container.

## Releasing a new version

1. Set `APP_VERSION` in `pc_inventory.py`, for example `"1.2.0"`, and commit.
2. Run `git tag v1.2.0 && git push origin main v1.2.0`. Or, on GitHub, go to **Releases → Draft a new release**, type `v1.2.0` as a new tag on `main`, and click **Publish release**.

The tag's **Build apps** run tests and builds every app, then creates a GitHub Release with `PC-Parts-Inventory.exe`, `PC-Parts-Inventory-macOS.zip` and the two Linux `.tar.gz` files attached. Every copy of the app offers the update the next time it checks.

## Development

```bash
python -m unittest discover -s tests -v   # database, build files, scanning, listings, two-computer sync and server tests
```

Server API: see the docstring at the top of [`server/sync_server.py`](server/sync_server.py).
