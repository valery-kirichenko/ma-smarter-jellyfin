# Smarter Jellyfin

Play the stereo master of an Atmos track in Music Assistant while keeping one Jellyfin library entry, its playlists and its track favorites. Smarter Jellyfin looks up the matching file when it prepares playback.

This Home Assistant app runs a complete Music Assistant server with an additional music source. It uses its own settings and database. Back up your existing app and stop it before starting Smarter Jellyfin, since both use the same ports.

## Install in Home Assistant

[![Add the Smarter Jellyfin repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fvalery-kirichenko%2Fma-smarter-jellyfin)

1. [Open the repository dialog](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fvalery-kirichenko%2Fma-smarter-jellyfin) and select **Add**. Alternatively, open **Settings → Apps → Install app → ⋮ → Repositories** and paste `https://github.com/valery-kirichenko/ma-smarter-jellyfin`.
2. Search the app store for **Smarter Jellyfin** and choose **Install**. The first build can take several minutes. Supported hosts are amd64 and aarch64.
3. Stop any running Music Assistant server on the same host. Start **Smarter Jellyfin**, open its web UI and complete setup. The app starts manually by default. Enable startup at boot for only one server.

## Configuration

1. In Home Assistant, open **Settings → System → Storage**. If your stereo files are on a NAS, add an SMB or NFS share with usage **Media**. Use a read-only account where possible. A share named `stereo` appears at `/media/stereo`.
2. In Smarter Jellyfin, open **Settings → Music → Add a music source**. Select **Smarter Jellyfin** and sign in with your existing Jellyfin account. Configure this source once for the library. Enabling another Jellyfin or Local Files source for the same music can create competing playback choices.
3. Open **Settings → Music → Smarter Jellyfin → Playback substitutions**. Set both folders, turn on **Use stereo substitutes**, and save.

| Setting | What to enter |
| --- | --- |
| Original folder in Jellyfin | The full folder prefix shown in Jellyfin Media Info, such as `/music/atmos`. Leave off the artist, album and track. |
| Substitute folder in Home Assistant | A dedicated directory below `/media` on your Home Assistant host. The default is `/media/stereo`. |
| Only substitute Dolby Digital Plus (E-AC-3) | Enabled by default. Turn it off to match other codecs in the original folder. |
| Play the original when no substitute is available | Enabled by default. Turn it off for a playback error when an eligible track has no valid match. |

The provider checks the original directory and codec. It does not inspect Atmos object metadata. Tracks outside the rule play normally. Use a trusted Jellyfin server and an account with playback and download access. Only users who manage all music sources can configure this provider.

### File matching

Keep the stereo substitutes outside Jellyfin's scanned library paths so that each song appears once. These example files match automatically.

```text
/music/atmos/Artist/Album/01 - Title.m4a
/media/stereo/Artist/Album/01 - Title.flac
```

The relative folder and filename stem must match exactly. A single two-channel FLAC, M4A, MP3, WAV, OGG, OPUS or AIFF file is eligible. A missing, ambiguous or unreadable match follows the fallback setting. Avoid symlinks.

For exceptions, create `stereo-map.json` in the substitute folder. Use relative paths with forward slashes.

```json
{
  "Artist/Album/01 - Title.m4a": "Artist/Album/01 Title.flac"
}
```

Start playback from a fresh queue and check the app log for `Using stereo master for Jellyfin item`. The library can still show the original codec. Smarter Jellyfin uses the stereo file's sample rate, bit depth and duration at playback. Your player may resample the audio. Track favorites refer to the original Jellyfin item. Toggling a heart changes the connected account's favorites.

## Updates

When a new Smarter Jellyfin version is available, open **Settings → Apps → Smarter Jellyfin → Update**. If needed, use **Check for updates** in the app store. Keep the same repository and app installed to preserve settings. Back up the app before upgrading. The app builds on the Home Assistant host during installation and updates.

To switch back to another Music Assistant installation, stop Smarter Jellyfin first. Changes to Jellyfin favorites and playlists remain on the server.

### For the repository owner

Use [Update Music Assistant](https://github.com/valery-kirichenko/ma-smarter-jellyfin/actions/workflows/update.yml) → **Run workflow** on the default branch. Leave the input at `latest` to select the newest stable Music Assistant server, or enter a stable version such as `2.11.1`. Use `revision` to release provider changes on the same server version.

The workflow builds the candidate on Linux amd64 and runs offline provider checks before committing a new Home Assistant app version. A failed build leaves the published version unchanged. The workflow runs on demand. A new upstream release by itself does not change the app. A provider API or dependency change may need a compatibility fix.

## Project

Smarter Jellyfin is an independent project. The provider has its own domain, `smarter_jellyfin`, setup flow and configuration. It is derived from the [Music Assistant Jellyfin provider](https://github.com/music-assistant/server/tree/2.11.1/music_assistant/providers/jellyfin). See [NOTICE](NOTICE) for attribution and [LICENSE](LICENSE) for license terms.
