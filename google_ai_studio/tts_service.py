import io
import wave
from pathlib import Path

from google import genai
from google.genai import types

import utils
import global_constants as gc
from robot_link import endpoints


def bare_pcm(data: bytes) -> bytes:
    """
    The PCM frames of a speech model's answer. The Gemini 3.8 models send a WAV file, the earlier ones the bare
    frames; the RDK X3 plays every byte it gets, so a header would be heard as a burst of noise.
    """
    if data[:4] != b'RIFF':
        return data
    with wave.open(io.BytesIO(data), mode='rb') as recording:
        audio_format = (recording.getnchannels(), recording.getsampwidth(), recording.getframerate())
        if audio_format != (1, 2, endpoints.SPEAKER_SAMPLE_RATE):
            raise ValueError(f'The speech came as (channels, bytes per sample, rate) {audio_format}, but the '
                             f'speakers need mono 16 bit at {endpoints.SPEAKER_SAMPLE_RATE} Hz.')
        return recording.readframes(recording.getnframes())


def text_to_speech(text_input: str,
                   client: genai.Client,
                   model_name: str,
                   voice_name: str = 'kore',
                   save_file: bool = False,
                   verbose: int = 0
                   ):
    """
    Generates speech from text using Google AI Studio's TTS model.
    This function sends a text prompt to the TTS model and returns the audio as bare PCM frames (mono, 16 bit,
    endpoints.SPEAKER_SAMPLE_RATE), saved to a file too with save_file.
    """
    if verbose >= 3:
        print(f'Generating speech for text:\n\t{text_input}')
    # # add 'Say ' prefix to the text input
    # text_input = f'Say "{text_input}"'
    response = client.models.generate_content(
        model=model_name,
        contents=text_input,
        config=types.GenerateContentConfig(
            response_modalities=['AUDIO'],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name))
            ),
        )
    )
    data = bare_pcm(response.candidates[0].content.parts[0].inline_data.data)

    if save_file:
        # Ensure the output folder exists
        Path(gc.OUTPUT_FOLDER_PATH).mkdir(parents=True, exist_ok=True)
        # Use the first 10 characters of the text as filename
        file_name = f'{text_input[:10].replace(" ", "_")}.wav'
        file_path = gc.OUTPUT_FOLDER_PATH + file_name
        if verbose >= 3:
            print(f'Saving audio to "{file_path}"')
        utils.save_wave_file(file_path=file_path, byte_data=data, verbose=verbose)  # Saves the file

    return data
