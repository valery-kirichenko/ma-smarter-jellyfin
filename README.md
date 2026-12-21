# Smarter Jellyfin

Play the stereo master of an Atmos track in Music Assistant while keeping one Jellyfin library entry, its playlists and its track favorites. Smarter Jellyfin looks up the matching file when it prepares playback.

Smarter Jellyfin is a standalone Music Assistant community provider. You can install it from the **Music Assistant Marketplace** (Community Catalog) or load it directly from GitHub in **Music Assistant DEV SERVER**.

## Install

### Music Assistant Marketplace (Community Catalog)

1. Open Music Assistant as an administrator and go to **Settings → Marketplace**.
2. Enable the **Community Catalog** if it is not already enabled.
3. Find **Smarter Jellyfin** and click **Install**.

### Music Assistant DEV SERVER (GitHub)

To test unreleased commits directly from GitHub:

1. Install **Music Assistant DEV SERVER** from the [official Music Assistant app repository](https://github.com/music-assistant/home-assistant-addon). If you are switching from another Music Assistant app, back it up and stop it before starting DEV SERVER on the same host. The apps use the same ports and have separate settings and databases.
2. Open **Music Assistant DEV SERVER → Configuration**. Set **Provider repository** (`provider_repo`) to `valery-kirichenko/ma-smarter-jellyfin`. Leave the server and frontend repository fields empty to use the bundled nightly build.
3. Save, then start or restart DEV SERVER. Open Music Assistant and complete the initial setup if prompted.

In the app's YAML configuration, the relevant fields look like this.

```yaml
server_repo: ""
frontend_repo: ""
provider_repo: valery-kirichenko/ma-smarter-jellyfin
```

DEV SERVER runs development builds. A provider fetched from GitHub runs with Music Assistant's access to your system. Use a repository and revision you trust.

## Configuration

1. In Home Assistant, open **Settings → System → Storage**. If your stereo files are on a NAS, add an SMB or NFS share with usage **Media**. Use a read-only account where possible. A share named `stereo` appears at `/media/stereo`.
2. In Music Assistant, open **Settings → Music → Add a music source → Smarter Jellyfin**. Sign in with your Jellyfin account and choose **All music libraries** or one or more specific Jellyfin music libraries. You can change the selected libraries anytime in **Settings → Music → Smarter Jellyfin → Music libraries**. Keep one active source for a given library to avoid competing playback choices from the built-in Jellyfin provider or Local Files.
3. Open **Settings → Music → Smarter Jellyfin → Playback substitutions**. Set your original and substitute folders (click **Add folder pair** to add more pairs), choose which codecs to substitute, turn on **Use stereo substitutes**, and save.

| Setting | What to enter |
| --- | --- |
| Music libraries | Required multi-select of Jellyfin music libraries to sync and search. Choose **All music libraries** or one or more specific libraries. |
| Original folder in Jellyfin | The full folder prefix shown in Jellyfin Media Info, such as `/music/atmos`. Leave off the artist, album and track. Use **Add folder pair** to map additional folders. |
| Substitute folder in Home Assistant | A dedicated directory below `/media` on your Home Assistant host. The default is `/media/stereo`. |
| Codecs to substitute | Required multi-select of Jellyfin audio codecs eligible for substitution. Defaults to **Dolby Digital Plus (E-AC-3 / Atmos)**; choose **All codecs** or any combination of codecs (such as E-AC-3, TrueHD, AC-3, DTS, FLAC, ALAC, AAC, MP3, Opus, Vorbis, PCM/WAV, DSD). |
| Play the original when no substitute is available | Enabled by default. Turn it off for a playback error when an eligible track has no valid match. |

The provider checks the configured folder pairs (most specific matching original folder first) and selected codecs. It does not inspect Atmos object metadata. Tracks outside the rules play normally. Use a trusted Jellyfin server and an account with playback and download access. Only users who manage all music sources can configure this provider.

### File matching

Keep the stereo substitutes outside Jellyfin's scanned library paths so that each song appears once. These example files match automatically.

```text
/music/atmos/Artist/Album/01 - Title.m4a
/media/stereo/Artist/Album/01 - Title.flac
```

The relative folder must match. Inside that folder, Smarter Jellyfin resolves two-channel FLAC, M4A, MP3, WAV, OGG, OPUS or AIFF files in this order:

1. An explicit entry in `stereo-map.json` (single relative path, or an ordered list of relative paths when one Atmos file combines multiple stereo tracks).
2. Exact filename stem match (ignoring extension).
3. Normalized filename stem match (ignoring case, punctuation/special symbols and leading zeroes on numbers).
4. Scored fallback across single-file and multi-part candidates (explicit leading track ranges such as `01-03 - ...` as well as contiguous numbered tracks whose titles and combined duration match), combining leading track numbers, edition-cleaned title similarity and Jellyfin-vs-stereo duration agreement with a confidence threshold and runner-up margin so shifted or mismatched tracks are not substituted by mistake.

A missing, incomplete, ambiguous or unreadable match follows the fallback setting. Multi-part stereo matches must share the same audio format (codec, sample rate, bit depth and two channels) so Music Assistant can concatenate them gaplessly. Avoid symlinks.

For exceptions, create `stereo-map.json` in the substitute folder. Use relative paths with forward slashes.

```json
{
  "Artist/Album/01 - Title.m4a": "Artist/Album/01 Title.flac",
  "Artist/Album/01-03 - Suite.m4a": [
    "Artist/Album/01 - Part I.flac",
    "Artist/Album/02 - Part II.flac",
    "Artist/Album/03 - Part III.flac"
  ]
}
```

Start playback from a fresh queue and check the app log for `Using stereo master for Jellyfin item`. The library can still show the original codec. Smarter Jellyfin uses the stereo file's sample rate, bit depth and duration at playback. Your player may resample the audio. Smarter Jellyfin reads ReplayGain and R128 track and album tags from stereo files when present and resets incompatible stored loudness when a track switches between the original and a stereo substitute, so Music Assistant can measure untagged audio. Track favorites refer to the original Jellyfin item. Toggling a heart changes the connected account's favorites.

## Updates

- **Marketplace:** When a new GitHub Release is published, the Community Catalog validates it and makes it available in **Settings → Marketplace**.
- **DEV SERVER:** Restart DEV SERVER to fetch the latest provider from the default branch. The startup log shows `Provider repository fetched` and the commit ID. Updating the DEV SERVER app updates its bundled Music Assistant build separately. To stay on a known revision, append `@<commit>` to `provider_repo`, replacing `<commit>` with the full Git commit ID. See the [provider repository options](https://github.com/music-assistant/home-assistant-addon/tree/main/music_assistant_dev#provider-repository-configuration).

## Verification

[GitHub Actions](https://github.com/valery-kirichenko/ma-smarter-jellyfin/actions/workflows/ci.yml) runs the Music Assistant Community Catalog validation workflow against the active server channels (`nightly`, `beta`, `2.11`) and runs offline discovery, setup, playback, and favorite checks using simulated Jellyfin data.

## Project

Smarter Jellyfin is an independent project. The provider has its own domain, `smarter_jellyfin`, setup flow and configuration. It is derived from the [Music Assistant Jellyfin provider](https://github.com/music-assistant/server/tree/2.11.1/music_assistant/providers/jellyfin). See [NOTICE](NOTICE) for attribution and [LICENSE](LICENSE) for license terms.
