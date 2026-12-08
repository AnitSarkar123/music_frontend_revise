# ...existing code...
import base64
from typing import List
import uuid
import modal
import os
# import boto3  # commented out: using Cloudinary instead
import cloudinary
import cloudinary.uploader
import cloudinary.api
from pydantic import BaseModel
import requests

from prompts import LYRICS_GENERATOR_PROMPT, PROMPT_GENERATOR_PROMPT

app = modal.App("music-generator")

image = (
    modal.Image.debian_slim()
    .apt_install("git")
    .pip_install_from_requirements("requirements.txt")
    .run_commands(["git clone https://github.com/ace-step/ACE-Step.git /tmp/ACE-Step", "cd /tmp/ACE-Step && pip install ."])
    .env({"HF_HOME": "/.cache/huggingface"})
    .add_local_python_source("prompts")
)

model_volume = modal.Volume.from_name(
    "ace-step-models", create_if_missing=True)
hf_volume = modal.Volume.from_name("qwen-hf-cache", create_if_missing=True)

music_gen_secrets = modal.Secret.from_name("music-gen-secret")

# Configure Cloudinary (ensure CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, CLOUDINARY_API_SECRET are set in environment / Modal secrets)
cloudinary.config(
    cloud_name=os.environ.get("CLOUDINARY_CLOUD_NAME"),
    api_key=os.environ.get("CLOUDINARY_API_KEY"),
    api_secret=os.environ.get("CLOUDINARY_API_SECRET"),
    secure=True
)
# ...existing code...

class AudioGenerationBase(BaseModel):
    audio_duration: float = 180.0
    seed: int = -1
    guidance_scale: float = 15.0
    infer_step: int = 60
    instrumental: bool = False


class GenerateFromDescriptionRequest(AudioGenerationBase):
    full_described_song: str


class GenerateFromImageRequest(AudioGenerationBase):
    image_url: str
    language: str = "english"


class GenerateWithCustomLyricsRequest(AudioGenerationBase):
    prompt: str
    lyrics: str


class GenerateWithDescribedLyricsRequest(AudioGenerationBase):
    prompt: str
    described_lyrics: str


# NOTE: renamed fields to reflect Cloudinary uploads; S3 fields/config are commented out below where applicable.
class GenerateMusicResponseS3(BaseModel):
    audio_public_id: str
    audio_url: str
    cover_image_public_id: str
    cover_image_url: str
    categories: List[str]


class GenerateMusicResponse(BaseModel):
    audio_data: str


@app.cls(
    image=image,
    gpu="L40S",
    volumes={"/models": model_volume, "/.cache/huggingface": hf_volume},
    secrets=[music_gen_secrets],
    scaledown_window=15
)
class MusicGenServer:
    @modal.enter()
    def load_model(self):
        from acestep.pipeline_ace_step import ACEStepPipeline
        from transformers import AutoModelForCausalLM, AutoTokenizer
        from diffusers import AutoPipelineForText2Image
        import torch

        # Music Generation Model
        self.music_model = ACEStepPipeline(
            checkpoint_dir="/models",
            dtype="bfloat16",
            torch_compile=False,
            cpu_offload=False,
            overlapped_decode=False
        )

        # Large Language Model (multimodal: text + image understanding)
        from transformers import Qwen2_5_VLForConditionalGeneration, AutoProcessor

        vl_model_id = "Qwen/Qwen2.5-VL-7B-Instruct"
        self.processor = AutoProcessor.from_pretrained(
            vl_model_id,
            cache_dir="/.cache/huggingface"
        )

        self.llm_model = Qwen2_5_VLForConditionalGeneration.from_pretrained(
            vl_model_id,
            torch_dtype="auto",
            device_map="auto",
            cache_dir="/.cache/huggingface"
        )

        # Stable Diffusion Model (thumbnails)
        self.image_pipe = AutoPipelineForText2Image.from_pretrained(
            "stabilityai/sdxl-turbo", torch_dtype=torch.float16, variant="fp16", cache_dir="/.cache/huggingface")
        self.image_pipe.to("cuda")

    def _generate(self, messages) -> str:
        """Run Qwen2.5-VL on a chat message list (supports text-only and image inputs)"""
        from qwen_vl_utils import process_vision_info

        text = self.processor.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True
        )

        image_inputs, _ = process_vision_info(messages)
        model_inputs = self.processor(
            [text],
            images=image_inputs,
            padding=True,
            return_tensors="pt",
        ).to(self.llm_model.device)

        generated_ids = self.llm_model.generate(
            model_inputs.input_ids,
            max_new_tokens=512
        )
        generated_ids = [
            output_ids[len(input_ids):] for input_ids, output_ids in zip(model_inputs.input_ids, generated_ids)
        ]

        return self.processor.batch_decode(
            generated_ids, skip_special_tokens=True)[0]

    def prompt_qwen(self, question: str):
        messages = [
            {"role": "user", "content": question}
        ]
        return self._generate(messages)

    def describe_image_for_music(
        self,
        image_url: str,
        language: str = "english",
        instrumental: bool = False,
    ) -> str:
        """Look at an image and write a music-generation prompt from it"""
        language_label = (language or "english").capitalize()
        vocal_hint = (
            "Assume the song is instrumental (no vocals)."
            if instrumental
            else "Assume the song has sung vocals."
        )
        instruction = (
            "You are a music director. Look at this image and describe the music it evokes. "
            "Write ONE rich paragraph as a music generation prompt covering: the mood and atmosphere "
            "of the scene, the genre and style that fits it, tempo, instruments, and vocal style. "
            f"{vocal_hint} "
            "Do NOT describe what the image looks like; describe ONLY the music it evokes. "
            f"The song style and lyrics must be in {language_label} language."
        )
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "image", "image": image_url},
                    {"type": "text", "text": instruction},
                ],
            }
        ]
        return self._generate(messages)

    def generate_prompt(self, description: str):
        # Insert description into template
        full_prompt = PROMPT_GENERATOR_PROMPT.format(user_prompt=description)

        # Run LLM inference and return that
        return self.prompt_qwen(full_prompt)

    def generate_lyrics(self, description: str):
        # Insert description into template
        full_prompt = LYRICS_GENERATOR_PROMPT.format(description=description)

        # Run LLM inference and return that
        return self.prompt_qwen(full_prompt)

    def generate_categories(self, description: str) -> List[str]:
        prompt = f"Based on the following music description, list 3-5 relevant genres or categories as a comma-separated list. For example: Pop, Electronic, Sad, 80s. Description: '{description}'"

        response_text = self.prompt_qwen(prompt)
        categories = [cat.strip()
                      for cat in response_text.split(",") if cat.strip()]
        return categories

    def generate_and_upload_to_s3(
            self,
            prompt: str,
            lyrics: str,
            instrumental: bool,
            audio_duration: float,
            infer_step: int,
            guidance_scale: float,
            seed: int,
            description_for_categorization: str
    ) -> GenerateMusicResponseS3:
        final_lyrics = "[instrumental]" if instrumental else lyrics
        print(f"Generated lyrics: \n{final_lyrics}")
        print(f"Prompt: \n{prompt}")

        # S3 client commented out (now using Cloudinary)
        # s3_client = boto3.client("s3")
        # bucket_name = os.environ["S3_BUCKET_NAME"]

        output_dir = "/tmp/outputs"
        os.makedirs(output_dir, exist_ok=True)
        output_path = os.path.join(output_dir, f"{uuid.uuid4()}.wav")

        self.music_model(
            prompt=prompt,
            lyrics=final_lyrics,
            audio_duration=audio_duration,
            infer_step=infer_step,
            guidance_scale=guidance_scale,
            save_path=output_path,
            manual_seeds=str(seed)
        )

        # Upload audio to Cloudinary (audio uses resource_type='video' on Cloudinary)
        audio_upload = cloudinary.uploader.upload(output_path, resource_type="video", folder="music-generator/audio")
        audio_public_id = audio_upload.get("public_id")
        audio_url = audio_upload.get("secure_url")
        try:
            os.remove(output_path)
        except Exception:
            pass

        # Thumbnail generation
        thumbnail_prompt = f"{prompt}, album cover art"
        image = self.image_pipe(
            prompt=thumbnail_prompt, num_inference_steps=2, guidance_scale=0.0).images[0]

        image_output_path = os.path.join(output_dir, f"{uuid.uuid4()}.png")
        image.save(image_output_path)

        # Upload image to Cloudinary
        image_upload = cloudinary.uploader.upload(image_output_path, resource_type="image", folder="music-generator/images")
        image_public_id = image_upload.get("public_id")
        image_url = image_upload.get("secure_url")
        try:
            os.remove(image_output_path)
        except Exception:
            pass

        # Category generation: "hip-hop", "rock"
        categories = self.generate_categories(description_for_categorization)

        return GenerateMusicResponseS3(
            audio_public_id=audio_public_id,
            audio_url=audio_url,
            cover_image_public_id=image_public_id,
            cover_image_url=image_url,
            categories=categories
        )

    @modal.fastapi_endpoint(method="POST",requires_proxy_auth=True)
    def generate(self) -> GenerateMusicResponse:
        output_dir = "/tmp/outputs"
        os.makedirs(output_dir, exist_ok=True)
        output_path = os.path.join(output_dir, f"{uuid.uuid4()}.wav")

        self.music_model(
            prompt="electronic rap",
            lyrics="[verse]\nWaves on the bass, pulsing in the speakers,\nTurn the dial up, we chasing six-figure features,\nGrinding on the beats, codes in the creases,\nDigital hustler, midnight in sneakers.\n\n[chorus]\nElectro vibes, hearts beat with the hum,\nUrban legends ride, we ain't ever numb,\nCircuits sparking live, tapping on the drum,\nLiving on the edge, never succumb.\n\n[verse]\nSynthesizers blaze, city lights a glow,\nRhythm in the haze, moving with the flow,\nSwagger on stage, energy to blow,\nFrom the blocks to the booth, you already know.\n\n[bridge]\nNight's electric, streets full of dreams,\nBass hits collective, bursting at seams,\nHustle perspective, all in the schemes,\nRise and reflective, ain't no in-betweens.\n\n[verse]\nVibin' with the crew, sync in the wire,\nGot the dance moves, fire in the attire,\nRhythm and blues, soul's our supplier,\nRun the digital zoo, higher and higher.\n\n[chorus]\nElectro vibes, hearts beat with the hum,\nUrban legends ride, we ain't ever numb,\nCircuits sparking live, tapping on the drum,\nLiving on the edge, never succumb.",
            audio_duration=180,
            infer_step=60,
            guidance_scale=15,
            save_path=output_path,
        )

        with open(output_path, "rb") as f:
            audio_bytes = f.read()

        audio_b64 = base64.b64encode(audio_bytes).decode("utf-8")

        os.remove(output_path)

        return GenerateMusicResponse(audio_data=audio_b64)

    @modal.fastapi_endpoint(method="POST",requires_proxy_auth=True)
    def generate_from_description(self, request: GenerateFromDescriptionRequest) -> GenerateMusicResponseS3:
        # Generating a prompt
        prompt = self.generate_prompt(request.full_described_song)

        # Generating lyrics
        lyrics = ""
        if not request.instrumental:
            lyrics = self.generate_lyrics(request.full_described_song)
        return self.generate_and_upload_to_s3(prompt=prompt, lyrics=lyrics,
                                              description_for_categorization=request.full_described_song, **request.model_dump(exclude={"full_described_song"}))

    @modal.fastapi_endpoint(method="POST",requires_proxy_auth=True)
    def generate_from_image(self, request: GenerateFromImageRequest) -> GenerateMusicResponseS3:
        # Understand the image and turn it into a music description
        full_described_song = self.describe_image_for_music(
            request.image_url,
            language=request.language,
            instrumental=request.instrumental,
        )
        print(f"[IMAGE] Music description generated from image:\n{full_described_song}")

        # Generating a prompt
        prompt = self.generate_prompt(full_described_song)

        # Generating lyrics
        lyrics = ""
        if not request.instrumental:
            lyrics = self.generate_lyrics(full_described_song)
        return self.generate_and_upload_to_s3(
            prompt=prompt,
            lyrics=lyrics,
            description_for_categorization=full_described_song,
            **request.model_dump(exclude={"image_url", "language"})
        )

    @modal.fastapi_endpoint(method="POST",requires_proxy_auth=True)
    def generate_with_lyrics(self, request: GenerateWithCustomLyricsRequest) -> GenerateMusicResponseS3:
        return self.generate_and_upload_to_s3(prompt=request.prompt, lyrics=request.lyrics,
                                              description_for_categorization=request.prompt, **request.model_dump(exclude={"prompt", "lyrics"}))

    @modal.fastapi_endpoint(method="POST",requires_proxy_auth=True)
    def generate_with_described_lyrics(self, request: GenerateWithDescribedLyricsRequest) -> GenerateMusicResponseS3:
        # Generating lyrics
        lyrics = ""
        if not request.instrumental:
            lyrics = self.generate_lyrics(request.described_lyrics)
        return self.generate_and_upload_to_s3(prompt=request.prompt, lyrics=lyrics,
                                              description_for_categorization=request.prompt, **request.model_dump(exclude={"described_lyrics", "prompt"}))


@app.local_entrypoint()
def main():
    server = MusicGenServer()
    endpoint_url=server.generate_with_lyrics.get_web_url()

    request_data = GenerateWithCustomLyricsRequest(
        prompt="background music for parties, radio broadcasts, streaming platforms, female voice",
        lyrics="""[Verse]
I don't care about the view
'Cause I exist for me and you
I live my whole life in this planter
I can't find my car so just call me the
Horny gardener

[Verse 2]
Mayflies land on me and tell me they just moved to town
Remind me of my cousin Dottie she could put five hundred seeds down
Used to have a little guy sit beside me but he died in '22
Hmm I think that I was that little guy
Whoa Tongue slip it wasn't mutual

[Chorus]
Sticky green time in the flowery bob
My top shelf's looking good enough to chew
Right now every fly in the town is talking to me and buzzing too
Daisy Daisy can you come outside to play or else
I'll put a garden stake through you

[Verse 3]
All the buzzers lockin' up their stems and suckin' up their cuticles
She breathes my air I got her light I'm like her cute little cubical
Some caring soul in my seat might say I'm rotting away it's pitiful
But she's the reason I go on and on and every single root'll crawl

[Chorus]
Sticky green time in the flowery bob
My top shelf's looking good enough to chew
Right now every fly in the town is talking to me and buzzing too
Daisy Daisy can you come outside to play or else
I'll put a garden stake through you
Oh my pot
Don't scrape
Oh no

[Verse 4]
Ah hah ahhah ahhah oohhh
Ah ahhahhahhah oh Hah
Ohhh oooh Oooh ohhh
Ah hhah Oh""",
        guidance_scale=15
    )
    headers={
        "Modal-Key":"wk-RF99USquwsHOb48J9HLGUW",
        "Modal-Secret":"ws-x80AYQ1ShBP0J8OyNuwDu8"
    }

    payload = request_data.model_dump()

    response = requests.post(endpoint_url, json=payload,headers=headers)
    response.raise_for_status()
    result = GenerateMusicResponseS3(**response.json())

    print(
        f"Success: audio_public_id={result.audio_public_id} audio_url={result.audio_url} cover_image_public_id={result.cover_image_public_id} cover_image_url={result.cover_image_url} categories={result.categories}")

    # audio_bytes = base64.b64decode(result.audio_data)
    # output_filename = "generated.wav"
    # with open(output_filename, "wb") as f:
    #     f.write(audio_bytes)
# ...existing code...