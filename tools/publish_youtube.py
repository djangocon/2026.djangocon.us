# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "google-api-python-client",
#     "google-auth-oauthlib",
#     "python-frontmatter",
#     "rich",
#     "typer",
# ]
# ///
"""
Make the year's YouTube playlist and its videos public.

    uv run tools/publish_youtube.py PLAYLIST_ID --dry-mode      # show what would change
    uv run tools/publish_youtube.py PLAYLIST_ID --only VIDEO_ID # publish one video (and the playlist)
    uv run tools/publish_youtube.py PLAYLIST_ID                 # publish the playlist and every video

Videos come from the playlist plus every talk's `youtube_id` in front matter,
so a talk video that was never added to the playlist still gets published (and
is flagged). Videos still uploading or processing are skipped.

Uses the same YouTube sign-in as the other sync scripts (see tools/README.md).
Before changing anything the current privacy settings are saved to
OUTPUT_DIR/backups/privacy-<timestamp>.json; --restore BACKUP_FILE puts them back.
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qs, urlparse

import typer
from rich.table import Table

from frontmatter_to_youtube import CONFIG_DIR, ROOT, console, load_talks, show_channels, youtube_client

app = typer.Typer(add_completion=False)

# videos.update replaces the whole status part, so these are carried over as-is.
VIDEO_STATUS_KEEP = (
    "embeddable",
    "license",
    "publicStatsViewable",
    "selfDeclaredMadeForKids",
    "containsSyntheticMedia",
)


def playlist_id_from(playlist: str) -> str:
    if playlist.startswith("http"):
        ids = parse_qs(urlparse(playlist).query).get("list")
        if not ids:
            raise typer.BadParameter(f"No list= parameter in {playlist!r}")
        return ids[0]
    return playlist


def get_playlist(youtube, playlist_id: str) -> dict:
    items = youtube.playlists().list(part="snippet,status", id=playlist_id).execute().get("items", [])
    if not items:
        raise typer.BadParameter(f"Playlist {playlist_id!r} not found for this channel. Is the ID complete?")
    return items[0]


def playlist_video_ids(youtube, playlist_id: str) -> list[str]:
    ids, page_token = [], None
    while True:
        response = (
            youtube.playlistItems()
            .list(part="contentDetails", playlistId=playlist_id, maxResults=50, pageToken=page_token)
            .execute()
        )
        ids += [item["contentDetails"]["videoId"] for item in response.get("items", [])]
        page_token = response.get("nextPageToken")
        if not page_token:
            return ids


def get_videos(youtube, video_ids: list[str]) -> dict[str, dict]:
    videos = {}
    for start in range(0, len(video_ids), 50):
        response = youtube.videos().list(part="snippet,status", id=",".join(video_ids[start : start + 50])).execute()
        videos.update({item["id"]: item for item in response.get("items", [])})
    return videos


def set_video_privacy(youtube, video: dict, privacy: str, publish_at: str | None = None) -> None:
    status = {key: video["status"][key] for key in VIDEO_STATUS_KEEP if key in video["status"]}
    status["privacyStatus"] = privacy
    if publish_at and privacy == "private":
        status["publishAt"] = publish_at
    youtube.videos().update(part="status", body={"id": video["id"], "status": status}).execute()


def set_playlist_privacy(youtube, playlist: dict, privacy: str) -> None:
    """playlists.update needs the snippet title too, so send the current snippet back."""
    snippet = {
        key: playlist["snippet"][key]
        for key in ("title", "description", "defaultLanguage")
        if key in playlist["snippet"]
    }
    body = {"id": playlist["id"], "snippet": snippet, "status": {"privacyStatus": privacy}}
    youtube.playlists().update(part="snippet,status", body=body).execute()


def restore_from_backup(youtube, backup: Path, assume_yes: bool) -> None:
    saved = json.loads(backup.read_text())
    count = len(saved["videos"]) + (1 if saved.get("playlist") else 0)
    if not assume_yes and not typer.confirm(f"Restore privacy on {count} items from {backup}?"):
        raise typer.Abort()
    videos = get_videos(youtube, list(saved["videos"]))
    for video_id, old in saved["videos"].items():
        if video_id in videos:
            set_video_privacy(youtube, videos[video_id], old["privacyStatus"], old.get("publishAt"))
    if saved.get("playlist"):
        playlist = get_playlist(youtube, saved["playlist"]["id"])
        set_playlist_privacy(youtube, playlist, saved["playlist"]["privacyStatus"])
    console.print(f"[green]Restored {count} items.")


@app.command()
def main(
    playlist: Annotated[str | None, typer.Argument(help="Playlist ID or URL")] = None,
    dry_mode: Annotated[
        bool, typer.Option("--dry-mode", "--dry-run", help="Show what would change without updating YouTube")
    ] = False,
    only: Annotated[
        list[str] | None, typer.Option(help="Limit videos to these video IDs or talk file names (repeatable)")
    ] = None,
    privacy: Annotated[str, typer.Option(help="Privacy to set: public or unlisted")] = "public",
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask before updating YouTube")] = False,
    output_dir: Annotated[Path, typer.Option(help="Where to write backups/")] = ROOT / ".youtube-sync",
    restore: Annotated[Path | None, typer.Option(help="Restore privacy settings from a backup file and exit")] = None,
    client_secrets: Annotated[Path, typer.Option(help="OAuth client secret JSON from Google Cloud")] = CONFIG_DIR
    / "client_secret.json",
    token: Annotated[Path, typer.Option(help="Where to cache the signed-in OAuth token")] = CONFIG_DIR / "token.json",
) -> None:
    if privacy not in ("public", "unlisted"):
        raise typer.BadParameter("--privacy must be public or unlisted")
    youtube = youtube_client(client_secrets, token)
    show_channels(youtube)
    if restore:
        restore_from_backup(youtube, restore, yes)
        return
    if not playlist:
        raise typer.BadParameter("Pass the playlist ID or URL.")

    playlist_item = get_playlist(youtube, playlist_id_from(playlist))
    console.print(f"Playlist: {playlist_item['snippet']['title']} ({playlist_item['status']['privacyStatus']})")

    talks = {t.youtube_id: t for t in load_talks()}
    in_playlist = playlist_video_ids(youtube, playlist_item["id"])
    video_ids = list(dict.fromkeys(in_playlist + list(talks)))
    if only:
        video_ids = [
            v
            for v in video_ids
            if v in only or (v in talks and (talks[v].path.stem in only or talks[v].path.name in only))
        ]
    videos = get_videos(youtube, video_ids)

    table = Table("Video", "Title", "Now", "Note")
    to_change = []
    for video_id in video_ids:
        video = videos.get(video_id)
        if video is None:
            table.add_row(
                video_id, talks[video_id].path.stem if video_id in talks else "", "?", "[red]not found / not ours"
            )
            continue
        status = video["status"]
        notes = []
        if video_id not in in_playlist:
            notes.append("[yellow]not in playlist")
        if video_id not in talks:
            notes.append("[yellow]no talk file")
        if status.get("uploadStatus") != "processed":
            notes.append(f"[red]skipped: {status.get('uploadStatus')}")
        elif status["privacyStatus"] != privacy:
            to_change.append(video)
            notes.append(f"[green]→ {privacy}")
        table.add_row(video_id, video["snippet"]["title"][:60], status["privacyStatus"], ", ".join(notes))
    console.print(table)

    change_playlist = playlist_item["status"]["privacyStatus"] != privacy
    console.print(
        f"{len(to_change)} videos to make {privacy}; playlist {'→ ' + privacy if change_playlist else 'already ' + privacy}."
    )
    if dry_mode or not (to_change or change_playlist):
        return
    if not yes and not typer.confirm(f"Make these {privacy} on YouTube?"):
        raise typer.Abort()

    backup = output_dir / "backups" / f"privacy-{datetime.now():%Y%m%d-%H%M%S}.json"
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text(
        json.dumps(
            {
                "playlist": {"id": playlist_item["id"], "privacyStatus": playlist_item["status"]["privacyStatus"]}
                if change_playlist
                else None,
                "videos": {
                    v["id"]: {key: v["status"][key] for key in ("privacyStatus", "publishAt") if key in v["status"]}
                    for v in to_change
                },
            },
            indent=2,
        )
    )
    console.print(f"[dim]Backed up current privacy to {backup}")

    for video in to_change:
        set_video_privacy(youtube, video, privacy)
        console.print(f"[green]{privacy}:[/] {video['id']} {video['snippet']['title']}")
    if change_playlist:
        set_playlist_privacy(youtube, playlist_item, privacy)
        console.print(f"[green]Playlist {privacy}:[/] {playlist_item['snippet']['title']}")


if __name__ == "__main__":
    app()
