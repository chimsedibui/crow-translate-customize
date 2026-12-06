from types import SimpleNamespace

from py_crow_tool.core.captions import CaptionComposer, CaptionEvent, wrap_words
from py_crow_tool.services.captions import CaptionService, GoogleSpeechStream, to_16k_mono


def partial(stable: str, tentative: str = "") -> CaptionEvent:
    return CaptionEvent("partial", stable, tentative)


def final(text: str) -> CaptionEvent:
    return CaptionEvent("final", text)


# ---- line wrapping ---------------------------------------------------------------------


def test_wrap_breaks_after_a_sentence_but_not_after_a_fragment():
    words = "Hey thanks for jumping on the call. Yeah. I know everybody is busy.".split()
    lines = [" ".join(words[a:b]) for a, b in wrap_words(words, 200)]
    assert lines == ["Hey thanks for jumping on the call.", "Yeah. I know everybody is busy."]


def test_wrap_breaks_before_a_word_that_would_overflow():
    words = ("word " * 30).split()
    for start, end in wrap_words(words, 40):
        assert len(" ".join(words[start:end])) <= 40
    assert sum(end - start for start, end in wrap_words(words, 40)) == 30


def test_wrap_keeps_an_overlong_single_word_whole():
    assert wrap_words(["x" * 100], 20) == [(0, 1)]


# ---- composer --------------------------------------------------------------------------


def test_newest_words_stay_tentative_and_earlier_lines_are_done():
    composer = CaptionComposer(max_chars=30)
    composer.apply(partial("so basically what we're trying to figure out is how", "to ship"))
    live = composer.live_lines()
    assert [line.text for line in live] == ["so basically what we're trying", "to figure out is how to ship"]
    assert live[0].done and not live[1].done
    assert (live[1].stable, live[1].tentative) == ("to figure out is how", "to ship")


def test_a_line_with_tentative_words_is_never_done():
    composer = CaptionComposer(max_chars=20)
    composer.apply(partial("one two three four", "five six seven eight nine"))
    live = composer.live_lines()
    for line in live[:-1]:
        # a line whose words are still changing must not be treated as finished
        assert line.done == (line.tentative == "")


def test_a_final_moves_the_live_lines_into_the_finished_ones():
    composer = CaptionComposer()
    composer.apply(partial("can you hear", "me"))
    composer.apply(final("Can you hear me really nice to meet you?"))
    assert composer.live_lines() == []
    assert [line.text for line in composer.done_lines()] == ["Can you hear me really nice to meet you?"]
    assert composer.done_lines()[0].done


def test_transcript_has_finished_and_live_text_in_order():
    composer = CaptionComposer()
    composer.apply(final("First sentence here."))
    composer.apply(partial("second one", "coming"))
    assert composer.transcript() == "First sentence here.\nsecond one coming"


def test_clear_forgets_everything():
    composer = CaptionComposer()
    composer.apply(final("Some words are here."))
    composer.apply(partial("more"))
    composer.clear()
    assert composer.done_lines() == [] and composer.live_lines() == [] and composer.transcript() == ""


def test_finished_lines_are_capped_but_a_limit_shows_only_the_newest():
    composer = CaptionComposer(keep=5)
    for number in range(9):
        composer.apply(final(f"Sentence number {number} is here."))
    assert [line.text for line in composer.done_lines()][0] == "Sentence number 4 is here."
    assert [line.text for line in composer.done_lines(2)] == ["Sentence number 7 is here.", "Sentence number 8 is here."]


def test_translations_attach_to_lines_by_text_and_survive_new_events():
    composer = CaptionComposer()
    composer.apply(final("Good morning everyone."))
    composer.set_translation("Good morning everyone.", "Chào buổi sáng mọi người.")
    assert composer.done_lines()[0].translation == "Chào buổi sáng mọi người."
    composer.apply(partial("and welcome"))
    assert composer.done_lines()[0].translation == "Chào buổi sáng mọi người."


def test_finished_lines_are_translated_once_and_the_current_line_only_on_request():
    composer = CaptionComposer(max_chars=30)
    composer.apply(final("Good morning everyone."))
    composer.apply(partial("so basically what we're trying to figure out is how", "to ship"))
    first_live_line = composer.live_lines()[0].text
    assert composer.untranslated() == ["Good morning everyone.", first_live_line]
    last = composer.live_lines()[-1].text
    assert last not in composer.untranslated()
    assert last in composer.untranslated(include_current=True)
    composer.set_translation("Good morning everyone.", "x")
    assert "Good morning everyone." not in composer.untranslated()


def test_translation_cache_is_bounded():
    composer = CaptionComposer(cache_limit=3)
    for number in range(6):
        composer.set_translation(f"line {number}", "x")
    assert not composer.has_translation("line 0")
    assert composer.has_translation("line 5")


# ---- the recogniser stream -------------------------------------------------------------


def _result(text: str, is_final: bool):
    return SimpleNamespace(is_final=is_final, alternatives=[SimpleNamespace(transcript=text)])


def _stream(events):
    stream = GoogleSpeechStream(
        capture=None, api_key="k", on_event=events.append, on_error=lambda message: None, speech=SimpleNamespace(), client=object()
    )
    return stream


def test_one_response_with_a_stable_chunk_and_a_tail_is_one_caption_not_two():
    # The bug this guards against: reading each non-final result as the whole caption made
    # the text flip between "can you hear me really" and "nice to meet you".
    events = []
    stream = _stream(events)
    stream._handle(SimpleNamespace(results=[_result("can you hear me really", False), _result("nice to meet you", False)]))
    assert [(e.kind, e.text) for e in events] == [("partial", "can you hear me really nice to meet you")]


def test_words_that_survive_two_updates_become_stable():
    events = []
    stream = _stream(events)
    stream._handle(SimpleNamespace(results=[_result("can you hear", False)]))
    stream._handle(SimpleNamespace(results=[_result("can you hear me really", False)]))
    assert (events[1].stable, events[1].tentative) == ("can you hear", "me really")


def test_an_unchanged_update_is_not_repeated():
    events = []
    stream = _stream(events)
    for _ in range(3):
        stream._handle(SimpleNamespace(results=[_result("hello there", False)]))
    assert len(events) == 1


def test_a_final_resets_stability_and_a_following_interim_starts_fresh():
    events = []
    stream = _stream(events)
    stream._handle(SimpleNamespace(results=[_result("hello there", False)]))
    stream._handle(SimpleNamespace(results=[_result("Hello there.", True), _result("how are", False)]))
    assert [(e.kind, e.stable, e.tentative) for e in events] == [
        ("partial", "", "hello there"),
        ("final", "Hello there.", ""),
        ("partial", "", "how are"),
    ]


def test_empty_results_are_ignored():
    events = []
    stream = _stream(events)
    stream._handle(SimpleNamespace(results=[SimpleNamespace(is_final=False, alternatives=[]), _result("  ", False)]))
    assert events == []


# ---- audio conversion ------------------------------------------------------------------


def test_stereo_48k_becomes_mono_16k():
    import numpy as np

    stereo = np.tile(np.array([[1000, -1000]], dtype=np.int16), (480, 1)).tobytes()
    mono = to_16k_mono(stereo, channels=2, rate=48000)
    assert len(mono) == 160
    assert abs(float(mono.max())) < 1e-6  # the two channels cancel


def test_44k_input_is_resampled_to_the_right_length():
    import numpy as np

    raw = (np.sin(np.linspace(0, 20, 4410)) * 8000).astype(np.int16).tobytes()
    assert len(to_16k_mono(raw, channels=1, rate=44100)) == 1600


# ---- service ---------------------------------------------------------------------------


class _Settings:
    def __init__(self, key):
        self.v2_api_key = key


class _FakeStream:
    def __init__(self, capture, key, **kwargs):
        self.kwargs = kwargs
        self.stopped = False

    def run(self):
        self.kwargs["on_listening"]()
        self.kwargs["on_event"](CaptionEvent("final", "hi there friend."))

    def stop(self):
        self.stopped = True


def test_service_refuses_to_start_without_a_key():
    errors = []
    service = CaptionService(_Settings(" "))
    service.start("mic", "en-US", on_event=print, on_error=errors.append, on_listening=print, on_stopped=print)
    assert not service.configured and not service.running
    assert errors and "API key" in errors[0]


def test_service_reports_a_missing_audio_device_instead_of_crashing():
    from py_crow_tool.services.captions import CaptionError

    def no_device(source):
        raise CaptionError("No default speakers found.")

    errors = []
    service = CaptionService(_Settings("key"), device_finder=no_device)
    service.start("loopback", "en-US", on_event=print, on_error=errors.append, on_listening=print, on_stopped=print)
    assert errors == ["No default speakers found."]


def test_service_runs_the_stream_on_a_worker_thread_and_reports_when_it_ends():
    import threading

    seen, stopped = [], threading.Event()
    service = CaptionService(
        _Settings("key"),
        capture_factory=lambda device: None,
        device_finder=lambda source: "device",
        stream_factory=_FakeStream,
    )
    service.start(
        "mic", "en-GB", on_event=seen.append, on_error=print, on_listening=lambda: seen.append("listening"), on_stopped=stopped.set
    )
    assert stopped.wait(2)
    assert seen[0] == "listening" and seen[1].text == "hi there friend."
    service.stop(wait=True)
    assert not service.running
