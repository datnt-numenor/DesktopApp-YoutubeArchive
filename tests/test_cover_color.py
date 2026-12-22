from pathlib import Path

import pytest
from fastapi import HTTPException
from PIL import Image, ImageDraw

import crud
import last_played
import main as app_module
from cover_color import MIN_CONTRAST, NEUTRAL, PAGE_BACKGROUND, WHITE, colors_from_image, contrast, cover_colors
from models import Playlist, PlaylistSource, PlaylistVideo, User, Video


def _rgb(value: str) -> tuple[float, float, float]:
    return tuple(int(value[index : index + 2], 16) / 255 for index in (1, 3, 5))


@pytest.mark.parametrize(
    "color",
    ["#ff0000", "#00ff00", "#0000ff", "#ffff00", "#00ffff", "#ff00ff", "#200a0a", "#0a0a30", "#ffe9d6", "#8a3f26"],
)
def test_colours_stay_readable_for_any_cover(color: str) -> None:
    colors = colors_from_image(Image.new("RGB", (336, 188), color))

    # Hex rounding may shave a hair off the target.
    assert contrast(_rgb(colors.accent), PAGE_BACKGROUND) >= MIN_CONTRAST - 0.1
    assert contrast(_rgb(colors.tint), WHITE) >= MIN_CONTRAST - 0.1


def test_grey_covers_use_the_neutral_colours() -> None:
    assert colors_from_image(Image.linear_gradient("L").convert("RGB")) == NEUTRAL


def test_letterbox_bars_do_not_decide_the_colour() -> None:
    image = Image.new("RGB", (336, 188), "#c01020")
    ImageDraw.Draw(image).rectangle((0, 0, 336, 22), fill="#0040ff")

    assert colors_from_image(image) == colors_from_image(Image.new("RGB", (336, 188), "#c01020"))


def test_missing_and_broken_covers_do_not_fail_the_page(tmp_path: Path) -> None:
    broken = tmp_path / "broken.webp"
    broken.write_bytes(b"not an image")

    assert cover_colors(tmp_path / "missing.webp") == NEUTRAL
    assert cover_colors(broken) == NEUTRAL


def test_a_replaced_cover_is_read_again(tmp_path: Path) -> None:
    import os

    cover = tmp_path / "cover.png"
    Image.new("RGB", (64, 36), "#c01020").save(cover)
    first = cover_colors(cover)
    Image.new("RGB", (64, 36), "#1030c0").save(cover)
    os.utime(cover, ns=(1, 1))

    assert cover_colors(cover) != first


async def _library(session, tmp_path: Path):
    owner = User(email="covers@example.com")
    playlist = Playlist(owner=owner, yt_playlist_id="covers", title="Covers", url="https://example.com")
    empty = Playlist(owner=owner, yt_playlist_id="custom-empty", title="Empty", url="custom://empty", source_type=PlaylistSource.CUSTOM)
    covers = []
    for index, color in enumerate(["#c01020", "#1030c0", "#10a040"]):
        path = tmp_path / f"cover{index}.png"
        Image.new("RGB", (336, 188), color).save(path)
        covers.append(path)
    videos = [
        Video(yt_video_id=f"v{index}", title=f"Song {index}", channel_name="Channel", duration=60,
              thumbnail_url=f"https://example.com/{index}.jpg", thumbnail_local_path=str(covers[index]) if index else None)
        for index in range(3)
    ]
    links = [
        PlaylistVideo(playlist=playlist, video=video, local_file_path=f"downloads/{video.yt_video_id}.mp3" if index != 1 else None)
        for index, video in enumerate(videos)
    ]
    session.add_all([owner, playlist, empty, *videos, *links])
    await session.commit()
    return owner, playlist, empty, videos


async def test_every_view_of_a_playlist_uses_the_same_cover(session, tmp_path: Path) -> None:
    owner, playlist, empty, videos = await _library(session, tmp_path)
    expected = min(video.id for video in videos if video.thumbnail_local_path)

    dashboard = {item.id: item for item in await crud.list_playlists(session, owner.id)}
    sidebar = {item.id: item for item in await crud.list_sidebar_playlists(session, owner.id)}
    detail = await crud.get_playlist_detail(session, playlist.id, owner.id)
    hidden_view = await crud.get_playlist_detail(session, playlist.id, owner.id, hidden_only=True)

    url = f"/thumbnail/{expected}"
    assert dashboard[playlist.id].cover_video_id == detail.cover_video_id == expected
    assert {dashboard[playlist.id].thumbnail_url, sidebar[playlist.id].thumbnail_url, detail.thumbnail_url, hidden_view.thumbnail_url} == {url}
    assert sidebar[playlist.id].video_count == 3
    assert dashboard[empty.id].thumbnail_url is None and sidebar[empty.id].video_count == 0


async def test_track_list_holds_only_saved_songs_and_is_owner_only(session, tmp_path: Path) -> None:
    owner, playlist, _empty, videos = await _library(session, tmp_path)
    other = User(email="other-covers@example.com")
    session.add(other)
    await session.commit()

    tracks = await app_module.playlist_tracks(playlist.id, session=session, current_user=owner)

    assert {track.id for track in tracks} == {videos[0].id, videos[2].id}
    assert all(track.stream_url == f"/stream/{track.id}" for track in tracks)
    with pytest.raises(HTTPException) as error:
        await app_module.playlist_tracks(playlist.id, session=session, current_user=other)
    assert error.value.status_code == 403


async def test_video_colours_endpoint(session, tmp_path: Path) -> None:
    owner, _playlist, _empty, videos = await _library(session, tmp_path)

    colors = await app_module.video_colors(videos[1].id, session=session, current_user=owner)
    assert colors.accent != NEUTRAL.accent

    with pytest.raises(HTTPException) as error:
        await app_module.video_colors(videos[0].id, session=session, current_user=owner)
    assert error.value.status_code == 404


async def test_continue_listening_remembers_and_falls_back(session, tmp_path: Path) -> None:
    owner, playlist, _empty, videos = await _library(session, tmp_path)
    playlists = await crud.list_playlists(session, owner.id)

    start = await app_module.build_continue_listening(session, owner, playlists)
    assert start["playlist"].id == playlist.id and start["title"] is None

    last_played.write_last_played(last_played.LastPlayed(playlist.id, videos[2].id))
    resumed = await app_module.build_continue_listening(session, owner, playlists)
    assert (resumed["video_id"], resumed["title"]) == (videos[2].id, "Song 2")

    # A song that was hidden since, a deleted playlist or a broken file must not break the dashboard.
    await crud.hide_playlist_video(session, playlist.id, videos[2].id, owner.id)
    assert (await app_module.build_continue_listening(session, owner, playlists))["title"] is None
    last_played.write_last_played(last_played.LastPlayed(9999, 1))
    assert (await app_module.build_continue_listening(session, owner, playlists))["playlist"].id == playlist.id
    last_played.LAST_PLAYED_PATH.write_text("{broken", encoding="utf-8")
    assert last_played.read_last_played() is None
    assert await app_module.build_continue_listening(session, owner, []) is None
