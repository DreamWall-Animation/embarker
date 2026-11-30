from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

from PySide6 import QtCore
import numpy as np

from embarker.decoder import (
    VideoContainer, MultiContainer, build_container, deserialize_container)
from embarker import preferences


class Playlist(QtCore.QObject):
    playlist_modified = QtCore.Signal()

    def __init__(
            self,
            media_paths=None,
            buffer_pre_size=20,
            buffer_post_size=60):

        super().__init__()
        self.muted = preferences.get('mute', False)
        self.volume = 1.0  # maximum 1.0

        self.buffer_pre_size = buffer_pre_size
        self.buffer_post_size = buffer_post_size

        self.frame = 0
        self.playback_start: int | None = None
        self.playback_end: int | None = None
        self.playback_loop: bool = True
        self.mute_annotations: bool = False
        self.frames_count = 0
        self._containers: list[VideoContainer] = []
        self.first_frames: dict[str, int] = dict()

        # by frame dicts
        self.frames_paths: dict[int, str] = dict()
        self.frames_frames: dict[int, int] = dict()  # global to media index
        self.frames_times: dict[int, float] = dict()
        self.frames_containers: dict[int, VideoContainer] = dict()
        self.frames_images: dict[int, object] = dict()

        # Dict to replace image for some frames:
        self.frames_images_overrides: dict[int, np.array] = dict()
        self.frames_fps: dict[int, float] = dict()
        self.frames_hasalpha: dict[int, bool] = dict()

        self.audio_samples: np.array = np.array([])
        self._audio_samples_source: np.array = np.array([])

        # startup
        if media_paths:
            self.load_medias(media_paths)

    def load_containers(self, containers_data):
        self._containers.clear()

        with ThreadPoolExecutor() as executor:
            containers = executor.map(
                lambda container_data: deserialize_container(container_data),
                containers_data)
            self._containers = [c for c in containers if c]
        return self.build_playlist()

    def load_medias(self, media_paths, metadatas=None, container_ids=None):
        self._containers.clear()
        metadatas = metadatas or [None] * len(media_paths)
        container_ids = container_ids or [None] * len(media_paths)

        with ThreadPoolExecutor() as executor:
            containers = executor.map(
                lambda args: build_container(*args),
                zip(media_paths, metadatas, container_ids))
            self._containers = [c for c in containers if c]

        return self.build_playlist()

    def build_playlist(self):
        self.first_frames.clear()
        self.frames_paths.clear()
        self.frames_images.clear()
        self.frames_hasalpha.clear()
        self.frames_times.clear()
        self.frames_images_overrides.clear()
        self.frames_count = 0
        previous_time = 0
        paths_durations = dict()

        for container in self._containers:
            self.first_frames[container.id] = self.frames_count
            # read first frame to get shape
            duration = container.length / container.fps
            paths_durations[container.path] = duration
            framerange = range(
                self.frames_count, self.frames_count + container.length)
            for video_frame, playlist_frame in enumerate(framerange):
                self.frames_times[playlist_frame] = (
                    previous_time + video_frame / container.fps)
                self.frames_frames[playlist_frame] = video_frame
                self.frames_paths[playlist_frame] = container.path
                self.frames_containers[playlist_frame] = container
                self.frames_fps[playlist_frame] = container.fps
                self.frames_hasalpha[playlist_frame] = container.has_alpha
            previous_time += duration  # for more accuracy
            self.frames_count += container.length

        # Decode current frame
        if self.frame > self.frames_count - 1:
            self.frame = max((self.frames_count - 1, 0))
        self.get_and_cache_frame(self.frame)
        # Concatenate audio
        self._build_audio()

        self.playlist_modified.emit()

        return self.frames_count, paths_durations

    def _build_audio(self):
        """concatenate containers audio arrays"""
        if not self.containers:
            self._audio_samples_source = np.array([])
            return self.playlist_modified.emit()
        self._audio_samples_source = np.concatenate(
            [c.audio_samples for c in self._containers], axis=0)
        self._update_audio_samples()

    def _update_audio_samples(self):
        volume = self.get_volume()
        if volume == 0:
            self.audio_samples = np.zeros(
                self._audio_samples_source.shape, dtype=np.float32)
            return
        self.audio_samples = self._audio_samples_source.copy()
        if volume != 1:
            gain = volume_to_gain(volume)
            self.audio_samples *= gain

    def get_volume(self):
        return self.volume if not self.muted else 0

    def set_volume(self, value):
        self.volume = value
        self._update_audio_samples()

    def set_mute(self, state):
        self.muted = state
        self._update_audio_samples()

    def get_container_index(self, frame=None):
        if not self.containers:
            return
        frame = self.frame if frame is None else frame
        container_to_find = self.frames_containers[frame]
        for i, container in enumerate(self._containers):
            if container.id == container_to_find.id:
                return i

    def clear(self):
        self._containers = []
        self.build_playlist()

    def remove_media(self, index=None):
        index = self.get_container_index() if index is None else index
        self._containers.pop(index)
        self.build_playlist()

    def replace_container(self, container_id, container):
        index = [c.id for c in self._containers].index(container_id)
        self._containers[index] = container
        self.build_playlist()

    def replace_media(
            self, media_path, container_id, metadata=None,
            sub_container_id=None, keep_id=True):

        index = [c.id for c in self._containers].index(container_id)
        original_container = self._containers[index]
        is_multi_container = isinstance(original_container, MultiContainer)

        # Create new container
        if is_multi_container:
            new_id = (sub_container_id or container_id) if keep_id else None
            container = build_container(media_path, metadata, new_id)
        else:
            if sub_container_id is not None:
                raise ValueError(
                    'sub_container_id argument can only be used if '
                    'container_id is a MultiContainer')
            new_id = container_id if keep_id else None
            container = build_container(media_path, metadata, new_id)

        if not container:
            return

        # Replace container
        if not is_multi_container:
            self._containers[index] = container
        elif not sub_container_id:
            sub_container_id = original_container.main_container.id
            original_container.replace_container(sub_container_id, container)
        else:
            original_container.replace_container(sub_container_id, container)

        self.build_playlist()

    def add_medias(
            self, media_paths, metadatas=None, container_ids=None, index=-1):
        index = len(self._containers) if index == -1 else index
        index = self.get_container_index() if index is None else index
        metadatas = metadatas or [None] * len(media_paths)
        container_ids = container_ids or [None] * len(media_paths)

        with ThreadPoolExecutor() as executor:
            containers = executor.map(
                lambda args: build_container(*args),
                zip(media_paths, metadatas, container_ids))
            new_containers = [c for c in containers if c]

        for i, container in enumerate(new_containers):
            self._containers.insert(index + i, container)

        self.build_playlist()

    def get_and_cache_frame(self, frame: int):
        try:
            return self.frames_images[frame]
        except KeyError:
            pass
        if not self.containers:
            return None
        container = self.frames_containers[frame]
        video_frame = self.frames_frames[frame]
        image = container.decode_frame(video_frame)
        self.frames_images[frame] = image
        return image

    def get_frames_to_cache(self):
        return get_frames_to_cache(
            self.frame,
            self.buffer_pre_size, self.buffer_post_size,
            self.frames_count)

    def clear_extra_cache(self):
        """
        Clear caches frame outside of asked cache range
        """
        to_keep = self.get_frames_to_cache() + list(self.first_frames.values())
        count = len(to_keep)
        if len(self.frames_images) < count:
            return
        for frame in list(self.frames_images):
            if frame not in to_keep:
                del self.frames_images[frame]
                if len(self.frames_images) < count:
                    return

    def get_playback_range(self):
        return (
            self.playback_start or 0,
            self.playback_end or self.frames_count - 1)

    def set_containters(self, containers):
        self._containers = containers
        self.build_playlist()

    @property
    def containers(self):
        return [self.frames_containers[f] for f in self.first_frames.values()]


@lru_cache()
def get_frames_to_cache(center, before, after, max_value, min_value=0):
    count = before + after  # if we cannot buffer before, we buffer more after
    first = max(min_value, center - before)
    last = min(max_value, first + count - 1)
    if last == max_value:
        first = last - count
    return list(range(first, last + 1))


def volume_to_gain(value, db_range=60):
    value = min(value, 1)
    return 10 ** ((value - 1) * db_range / 20)
