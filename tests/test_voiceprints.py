"""Perfis locais, VAD e sinais de voz independentes das APIs externas."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from src.crawler.chat_replay import ReplayIndex
from src.intelligence.phase_mapper import map_candidates
from src.intelligence.scoring import History, voice_emotion
from src.intelligence.transcriber import SpeechSegment, Transcript
from src.transcriber import speakers
from src.transcriber.speakers import RATE, Speakers, Turn, VoiceJob, build_voiceprint, classify_voice, identify_speakers
from src.transcriber.voiceprints import load_voiceprint, save_voiceprint, voiceprint_path
from src.utils.channel_identity import streamer_channel_groups
from test_panel_inventory import channel


def _wave(seconds: int, hz: float = 160) -> np.ndarray:
    return (.18 * np.sin(2 * np.pi * hz * np.arange(seconds * RATE) / RATE)).astype(np.float32)


class VoiceprintsTest(TestCase):
    def test_builds_and_loads_normalized_reference_and_rejects_invalid_media(self):
        with TemporaryDirectory(dir="temp") as scratch:
            path = Path(scratch) / "streamer.npy"
            self.assertIsNone(load_voiceprint(path))
            audio = _wave(20)

            def encode(parts):
                return [np.array([3., 4., 0.], dtype=np.float32) for _ in parts]

            with patch.object(speakers, "_vad", return_value=[(0, len(audio))]):
                self.assertEqual(build_voiceprint(audio, path, encode), path)
                self.assertTrue(path.is_file())
                np.testing.assert_allclose(load_voiceprint(path), [.6, .8, 0.])
                with self.assertRaisesRegex(ValueError, "15 a 30"):
                    build_voiceprint(_wave(8), path, encode)
            with patch.object(speakers, "_vad", return_value=[]):
                with self.assertRaisesRegex(ValueError, "fala limpa"):
                    build_voiceprint(audio, path, encode)
            np.testing.assert_allclose(load_voiceprint(path), [.6, .8, 0.])
            path.write_bytes(b"not an NPY file")
            with self.assertRaises(ValueError):
                load_voiceprint(path)

    def test_profile_identity_is_stable_across_platforms_and_legacy_save(self):
        kick, twitch = channel("kick"), channel("twitch")
        [(identity, group)] = list(streamer_channel_groups([kick, twitch]).items())
        self.assertEqual(set(group), {"kick", "twitch"})
        self.assertEqual(voiceprint_path(kick, identity=identity), voiceprint_path(twitch, identity=identity))
        saved = twitch.model_copy(update={"streamer_id": identity, "name": "Nome editado"})
        self.assertEqual(voiceprint_path(kick, identity=identity), voiceprint_path(saved))

    def test_classifies_four_labels_and_handles_provisional_reference(self):
        rows = [
            (.81, "incerto", True, False, "STREAMER"),
            (.19, "presencial", True, False, "PESSOA_PRESENTE"),
            (.19, "midia", True, False, "JOGO_MIDIA"),
            (.19, "incerto", True, False, "INCERTO"),
            (.45, "midia", True, False, "INCERTO"),
            (.89, "presencial", True, True, "INCERTO"),
            (.65, "incerto", False, False, "INCERTO"),
            (.82, "incerto", False, False, "STREAMER"),
            (.18, "midia", False, False, "INCERTO"),
            (None, "presencial", True, False, "INCERTO"),
        ]
        for score, context, confirmed, mixed, expected in rows:
            with self.subTest(expected=expected, score=score):
                self.assertEqual(classify_voice(score, context, confirmed=confirmed, mixed=mixed), expected)

    def test_emotion_counts_streamer_and_only_counts_guests_in_irl(self):
        result = Speakers(reference="confirmed", backend="ecapa", turns=[
            Turn(start=0, end=5, speaker="STREAMER", similarity=.9, level=-30, pitch=130),
            Turn(start=5, end=10, speaker="STREAMER", similarity=.9, level=-13, pitch=220),
            Turn(start=10, end=15, speaker="INCERTO", similarity=.1, level=-70, pitch=80),
            Turn(start=15, end=20, speaker="INCERTO", similarity=.1, level=-3, pitch=340),
            Turn(start=20, end=25, speaker="INCERTO", level=-2, pitch=320),
        ])
        self.assertGreater(voice_emotion(result, 5, 10), voice_emotion(result, 0, 5))
        self.assertIsNone(voice_emotion(result, 15, 20, context="midia"))
        self.assertIsNone(voice_emotion(result, 15, 20, context="presencial"))
        self.assertIsNone(voice_emotion(result, 20, 25, context="presencial", irl=True))
        self.assertGreater(voice_emotion(result, 15, 20, context="presencial", irl=True, phase_window=(10, 20)), .5)

    def test_transcribed_reactions_only_boost_identified_voices(self):
        result = Speakers(reference="confirmed", turns=[
            Turn(start=0, end=5, speaker="STREAMER", similarity=.9, level=-22, pitch=160),
            Turn(start=5, end=10, speaker="INCERTO", similarity=.10, level=-10, pitch=230),
        ])
        game = SpeechSegment(start=5, end=10, text="Meu Deus, que susto!", words=[])
        transcript = Transcript(language="pt", segments=[game])
        neutral = voice_emotion(result, 0, 10, context="midia", transcript=transcript)
        self.assertEqual(neutral, voice_emotion(result, 0, 10, context="midia"))
        streamer = SpeechSegment(start=0, end=5, text="Não acredito, que susto!", words=[])
        transcript.segments.insert(0, streamer)
        self.assertGreater(voice_emotion(result, 0, 10, context="midia", transcript=transcript), neutral)

    def test_missing_speechbrain_uses_vad_and_acoustics_without_identity(self):
        audio = _wave(20)
        job = VoiceJob(audio=[(Path("fixture.m4a"), 300, 20)], segments=[(301, 306), (310, 318)],
                       profile=Path("inexistente.npy"))
        for missing in ("speechbrain", "torch"):
            with (self.subTest(missing=missing), patch.object(speakers, "_decode", return_value=audio),
                  patch.object(speakers, "_vad", return_value=[(0, len(audio))]),
                  patch.object(speakers, "_encoder", side_effect=ModuleNotFoundError(name=missing)),
                  patch("builtins.print") as log):
                result = speakers._analyse(job, Path("ffmpeg.exe"), lambda _: None)
            self.assertEqual(result.backend, "acoustic")
            self.assertEqual([(turn.start, turn.end) for turn in result.turns], [(301, 306), (310, 318)])
            self.assertTrue(all(turn.speaker == "INCERTO" and turn.pitch is not None for turn in result.turns))
            self.assertIsNone(result.strength(301, 318))
            self.assertTrue(any("SpeechBrain/Torch" in call.args[0] for call in log.call_args_list))

    def test_encoder_uses_confirmed_reference_and_suggests_without_saving_it(self):
        audio = _wave(22)
        encode = lambda parts: [np.array([1., 0.], dtype=np.float32) for _ in parts]
        with TemporaryDirectory(dir="temp") as scratch:
            profile = Path(scratch) / "streamer.npy"
            job = VoiceJob(audio=[(Path("fixture.m4a"), 0, 22)], segments=[(1, 6)], profile=profile)
            with (patch.object(speakers, "_decode", return_value=audio),
                  patch.object(speakers, "_vad", return_value=[(0, len(audio))]),
                  patch.object(speakers, "_encoder", return_value=encode)):
                suggested = speakers._analyse(job, Path("ffmpeg"), lambda _: None)
                self.assertEqual(suggested.reference, "suggested")
                self.assertEqual(suggested.suggestion.duration, 22)
                self.assertFalse(profile.exists())
                save_voiceprint(profile, np.array([1., 0.], dtype=np.float32))
                confirmed = speakers._analyse(job, Path("ffmpeg"), lambda _: None)
                self.assertEqual(confirmed.reference, "confirmed")
                self.assertEqual(confirmed.label(1, 6), "STREAMER")
                self.assertIsNone(confirmed.suggestion)

    def test_skips_windows_without_speech_after_the_voice_reference_search(self):
        audio = _wave(5)
        progress = []
        job = VoiceJob(audio=[(Path("fixture.m4a"), 0, 1440)], segments=[(962, 964)],
                       profile=Path("inexistente.npy"))
        with (patch.object(speakers, "_decode", return_value=audio) as decode,
              patch.object(speakers, "_vad", return_value=[(0, len(audio))]),
              patch.object(speakers, "_encoder"),
              patch.object(speakers, "_suggestion", return_value=None) as suggestion):
            result = speakers._analyse(job, Path("ffmpeg.exe"), progress.append)
        self.assertEqual([call.args[2] for call in decode.call_args_list], [0, 240, 480, 960])
        self.assertEqual(suggestion.call_count, 3)
        self.assertEqual([(turn.start, turn.end) for turn in result.turns], [(962, 964)])
        self.assertEqual(progress, [i / 6 for i in range(1, 7)])

    def test_reference_change_invalidates_speaker_cache(self):
        transcript = Transcript(language="pt", segments=[SpeechSegment(start=0, end=4, text="fala", words=[])])
        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch)
            profile = directory / "perfil.npy"

            def worker(args, **kwargs):
                result = Speakers(backend="ecapa")
                Path(args[-2]).write_text(result.model_dump_json(), encoding="utf-8")
                return b""

            with patch.object(speakers, "run_bounded", side_effect=worker) as run:
                kwargs = dict(transcript=transcript, profile=profile, timeout=20)
                sources = [(directory / "audio.m4a", 0, 5)]
                before = identify_speakers(sources, Path("ffmpeg"), directory, **kwargs)
                cached = identify_speakers(lambda: self.fail("não deve recarregar o áudio"), Path("ffmpeg"), directory, **kwargs)
                self.assertEqual(before.cache_key, cached.cache_key)
                save_voiceprint(profile, np.array([1., 0.], dtype=np.float32))
                after = identify_speakers(sources, Path("ffmpeg"), directory, **kwargs)
            self.assertNotEqual(before.cache_key, after.cache_key)
            self.assertEqual(run.call_count, 2)

    def test_phase_labels_and_discards_game_dialogue_but_keeps_other_moments(self):
        segments = [
            SpeechSegment(start=35, end=50, text="Diálogo de personagem do jogo.", words=[]),
            SpeechSegment(start=125, end=143, text="Convidada conversa em pessoa.", words=[]),
            SpeechSegment(start=150, end=170, text="O streamer responde à convidada.", words=[]),
        ]
        transcript = Transcript(language="pt", segments=segments)
        evidence = Speakers(reference="confirmed", backend="ecapa", turns=[
            Turn(start=35, end=50, speaker="INCERTO", similarity=.1),
            Turn(start=125, end=143, speaker="INCERTO", similarity=.12),
            Turn(start=150, end=170, speaker="STREAMER", similarity=.95),
        ])

        def response(_, prompt, model, **kwargs):
            if model.__name__ == "PhaseMap":
                return model.model_validate({"phases": [
                    {"start": 0, "end": 100, "name": "Gameplay", "voice_context": "midia"},
                    {"start": 100, "end": 200, "name": "IRL", "voice_context": "presencial"},
                ]})
            source = json.loads(prompt.split("\n", 1)[1])
            if source["fase"]["voice_context"] == "midia":
                self.assertIn("[JOGO_MIDIA]", prompt)
                moment = dict(peak=34, payoff_end=50, title="Só o NPC fala", summary="Diálogo do NPC.", kind="fala")
            else:
                self.assertIn("[PESSOA_PRESENTE]", prompt)
                moment = dict(peak=144, payoff_end=171, title="Conversa presencial", summary="O streamer responde.", kind="reacao")
            return model.model_validate({"moments": [dict(moment, narrative=.9)]})

        from src.intelligence.llm_router import LLMRouter
        from src.utils.config import EnvironmentConfig

        router = LLMRouter(EnvironmentConfig())
        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch)
            with patch.object(router, "ask", side_effect=response), patch("src.intelligence.phase_mapper.discard") as log:
                result = map_candidates(router, evidence.linked(transcript), ReplayIndex(), [], [(0, 200)], History(),
                                        directory, budget=None, progress=lambda *_: None,
                                        source_transcript=transcript, speaker_evidence=evidence)
            labels = json.loads((directory / "speaker-labels.json").read_bytes())
        self.assertIn("Conversa presencial", [candidate.title for candidate in result])
        self.assertNotIn("Só o NPC fala", [candidate.title for candidate in result])
        self.assertTrue(any("fala de jogo" in str(call.args) for call in log.call_args_list))
        self.assertEqual([row[2] for row in labels], ["[JOGO_MIDIA]", "[PESSOA_PRESENTE]", "[STREAMER]"])
