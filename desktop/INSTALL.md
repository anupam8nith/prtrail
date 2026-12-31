# Install the prtrail app

prtrail reviews a pull request in the order the code runs. The app holds everything prtrail itself needs, Python
included. The demo works at once. A real review also needs Git and one model (see "Before your first real review").

The app is not signed with a paid certificate yet, so your computer warns you the first time. Only go past that
warning for a file you got from this project, and compare its checksum first (last section).

## Get a test build

Until there is a public release, the files are on the build's page in the repo's Actions tab. Sign in to GitHub with an
account that can see the repo, open the page, and scroll down to **Artifacts**. Download **prtrail-macos** or
**prtrail-windows** and unzip it. The other two artifacts are pictures from the build's own test.

Builds of the same version have the same file name, so delete older downloads first. The checksum tells two builds
apart (last section). If you installed an earlier build, quit prtrail, then install over it. Your reviews stay.

## Mac (Apple silicon, macOS 13 or newer)

1. Open `prtrail-<version>-macos-arm64.dmg` and drag **prtrail** onto **Applications**.
2. Open prtrail from Applications. macOS says it can't check the app for malicious software. Click **Done**, not
   **Move to Trash**.
3. Open **System Settings**, then **Privacy & Security**, and scroll down to **Security**. Click **Open Anyway** next
   to the line about prtrail. The button is there for about an hour after step 2; if it is gone, repeat step 2.
4. Enter your login password and confirm with **Open** or **Open Anyway**.

You do this once for each build you download. Holding Control and clicking the app does not get past this warning on current macOS.
If the Mac is managed by a company, these settings may be locked. Source:
[Apple, Safely open apps on your Mac](https://support.apple.com/en-us/102445) and
[Open a Mac app from an unknown developer](https://support.apple.com/guide/mac-help/mh40616/mac).

An Intel Mac can't run this build. Use the command line version there.

## Windows (Windows 11, or 64-bit Windows 10 version 1809 or newer)

1. Open `prtrail-<version>-windows-x64-setup.exe`.
2. Windows shows "Windows protected your PC". Click **More info**, then **Run anyway**. A browser may also ask you to
   keep the download.
3. Follow the installer. It installs for your user only and needs no administrator.

If **Smart App Control** is on (some Windows 11 PCs), Windows blocks the app and there is no button to allow one app.
Turning Smart App Control off is possible in Windows Security, but it lowers the protection of the whole PC, so the
command line version is the better choice there. A company PC may block unsigned apps too. Source:
[Microsoft, SmartScreen reputation](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation)
and [Smart App Control FAQ](https://support.microsoft.com/en-us/windows/security/threat-malware-protection/smart-app-control-frequently-asked-questions).

The window uses Microsoft's WebView2 runtime, which Windows 11 includes. If it is missing, prtrail says so and opens
Microsoft's download page.

## Before your first real review

The app's start screen has a **Setup** card that checks all of this and says what is missing.

- **Git**, for every real review.
- **GitHub CLI**, signed in with `gh auth login`, for pull request links. Local branches work without it.
- **One model:** Claude Code signed in, Codex signed in, or an Anthropic API key. A key you paste is used until you quit
  the app and is not saved. An `ANTHROPIC_API_KEY` from your shell or Windows settings is picked up by itself.

**Check the cost** shows an estimate before anything is sent to a model. Nothing starts until you press
**Start the review**.

## Your data

Reviews are saved on your computer in the `.prtrail` folder of your home folder, the same place the command line version
uses, so both show the same reviews. The app's log is `desktop.log` in that folder.

Quitting during a review saves it as paused. Open it again and press **Resume**.

## Remove it

- **Mac:** drag prtrail from Applications to the Trash.
- **Windows:** Settings, Apps, Installed apps, prtrail, Uninstall.

Your reviews stay. Delete the `.prtrail` folder too if you want them gone.

## Compare the checksum

- **Mac:** `shasum -a 256 ~/Downloads/prtrail-<version>-macos-arm64.dmg`
- **Windows (PowerShell):** `Get-FileHash $HOME\Downloads\prtrail-<version>-windows-x64-setup.exe`

The result has to match the line in the `SHA256SUMS` file that comes with the download.
