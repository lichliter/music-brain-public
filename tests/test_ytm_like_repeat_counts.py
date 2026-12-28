"""A change in physical LM repetitions is a scope veto, not a private row failure."""


X, Y, Z, SHARED = ("v" + str(i).zfill(10) for i in range(4))


def _public(video):
    return dict(videoId=video, title="Song", artists=[{"name": "Ada"}], likeStatus="LIKE",
                isAvailable=True, videoType="MUSIC_VIDEO_TYPE_OMV", setVideoId=None)
