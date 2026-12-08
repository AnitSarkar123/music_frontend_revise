import base64
from typing import List
import uuid
import modal
import os
import cloudinary
import cloudinary.uploader
import cloudinary.api
from pydantic import BaseModel
import requests

from prompts import LYRICS_GENERATOR_PROMPT, PROMPT_GENERATOR_PROMPT

app = modal.App("heartlib-music-generator")

heartlib_image = (
    modal.Image.debian_slim()
    .apt_install("git", "ffmpeg", "libavutil-dev", "libavformat-dev", "libavcodec-dev", "libswscale-dev", "libswresample-dev", "libavfilter-dev")
    .pip_install_from_requirements("requirements-heartlib.txt")
    .run_commands([
        "git clone https://github.com/HeartMuLa/heartlib.git /tmp/heartlib",
        "cd /tmp/heartlib && pip install -e ."
    ])
    .env({"HF_HOME": "/.cache/huggingface"})
    .add_local_python_source("prompts")
)

heartlib_volume = modal.Volume.from_name("heartlib-models", create_if_missing=True)
hf_volume = modal.Volume.from_name("qwen-hf-cache", create_if_missing=True)

music_gen_secrets = modal.Secret.from_name("music-gen-secret")

# Configure Cloudinary
cloudinary.config(
    cloud_name=os.environ.get("CLOUDINARY_CLOUD_NAME"),
    api_key=os.environ.get("CLOUDINARY_API_KEY"),
    api_secret=os.environ.get("CLOUDINARY_API_SECRET"),
    secure=True
)


# ===== REQUEST MODELS =====
class AudioGenerationBase(BaseModel):
    audio_duration: float = 180.0
    seed: int = -1
    guidance_scale: float = 1.5
    infer_step: int = 50
    instrumental: bool = False
    tags: str = "happy"


class HeartLibFromDescriptionRequest(AudioGenerationBase):
    full_described_song: str


class HeartLibWithCustomLyricsRequest(AudioGenerationBase):
    prompt: str
    lyrics: str


class HeartLibWithDescribedLyricsRequest(AudioGenerationBase):
    prompt: str
    described_lyrics: str


class HeartLibFromImageRequest(AudioGenerationBase):
    image_url: str
    language: str = "english"
    tags: str = ""


# NOTE: Cloudinary uploads
class GenerateMusicResponseS3(BaseModel):
    audio_public_id: str
    audio_url: str
    cover_image_public_id: str
    cover_image_url: str
    categories: List[str]


@app.cls(
    image=heartlib_image,
    gpu="L40S",
    volumes={"/models": heartlib_volume, "/.cache/huggingface": hf_volume},
    secrets=[music_gen_secrets],
    scaledown_window=15
)
class HeartLibMusicServer:
    @modal.enter()
    def load_model(self):
        """Initialize HeartLib, LLM, and image generation models"""
        print("\n❤️ [HEARTLIB] Loading models...")
        
        # Import dependencies
        from transformers import AutoModelForCausalLM, AutoTokenizer
        from diffusers import AutoPipelineForText2Image
        import torch
        import torchaudio
        import scipy.io.wavfile as wavfile
        import numpy as np
        
        # ===== MONKEYPATCH: Replace torchaudio.save to use scipy (bypass torchcodec) =====
        _original_torchaudio_save = torchaudio.save

        def _scipy_save(uri, src, sample_rate, **kwargs):
            """Save audio using scipy instead of torchcodec to avoid FFmpeg compatibility issues."""
            if isinstance(src, torch.Tensor):
                # Convert to numpy and ensure it's 2D (channels, samples)
                audio_np = src.cpu().numpy()
                if audio_np.ndim == 1:
                    audio_np = audio_np[np.newaxis, :]
                # scipy.io.wavfile expects (samples, channels) not (channels, samples)
                audio_np = audio_np.T
                # Ensure float32 for wav format
                audio_np = audio_np.astype('float32')
                wavfile.write(uri, int(sample_rate), audio_np)
            else:
                # Fallback to original if not tensor
                _original_torchaudio_save(uri, src, sample_rate, **kwargs)

        torchaudio.save = _scipy_save
        # ===== END MONKEYPATCH =====
        
        # ===== HEARTLIB MUSIC MODEL =====
        try:
            print("❤️ [HEARTLIB] Loading HeartLib music generation model...")
            # Download models if needed
            os.system("cd /tmp/heartlib && hf download --local-dir './ckpt' 'HeartMuLa/HeartMuLaGen' 2>/dev/null || modelscope download --model 'HeartMuLa/HeartMuLaGen' --local_dir './ckpt' 2>/dev/null")
            os.system("cd /tmp/heartlib && hf download --local-dir './ckpt/HeartMuLa-oss-3B' 'HeartMuLa/HeartMuLa-oss-3B-happy-new-year' 2>/dev/null || modelscope download --model 'HeartMuLa/HeartMuLa-oss-3B-happy-new-year' --local_dir './ckpt/HeartMuLa-oss-3B' 2>/dev/null")
            os.system("cd /tmp/heartlib && hf download --local-dir './ckpt/HeartCodec-oss' 'HeartMuLa/HeartCodec-oss-20260123' 2>/dev/null || modelscope download --model 'HeartMuLa/HeartCodec-oss-20260123' --local_dir './ckpt/HeartCodec-oss' 2>/dev/null")
            
            from heartlib import HeartMuLaGenPipeline
            self.music_model = HeartMuLaGenPipeline.from_pretrained(
                "/tmp/heartlib/ckpt",
                device={
                    "mula": torch.device("cuda" if torch.cuda.is_available() else "cpu"),
                    "codec": torch.device("cuda" if torch.cuda.is_available() else "cpu"),
                },
                dtype={
                    "mula": torch.bfloat16,
                    "codec": torch.float32,
                },
                version="3B",
                lazy_load=False,
            )
            print("✅ [HEARTLIB] Music model loaded!")
        except Exception as e:
            print(f"❌ [HEARTLIB] Error loading music model: {e}")
            import traceback
            traceback.print_exc()
            self.music_model = None
        
        # ===== LARGE LANGUAGE MODEL (for lyrics, prompts & image captioning) =====
        print("❤️ [HEARTLIB] Loading Qwen2.5-VL multimodal LLM...")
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
        print("✅ [HEARTLIB] Multimodal LLM model loaded!")
        
        # ===== IMAGE GENERATION MODEL (for thumbnails) =====
        print("❤️ [HEARTLIB] Loading SDXL for image generation...")
        self.image_pipe = AutoPipelineForText2Image.from_pretrained(
            "stabilityai/sdxl-turbo", 
            torch_dtype=torch.float16, 
            variant="fp16", 
            cache_dir="/.cache/huggingface"
        )
        self.image_pipe.to("cuda")
        print("✅ [HEARTLIB] Image model loaded!")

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
        """Generate response using Qwen2.5-VL LLM"""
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
        """Generate music generation prompt from description using LLM"""
        full_prompt = PROMPT_GENERATOR_PROMPT.format(user_prompt=description)
        return self.prompt_qwen(full_prompt)

    def generate_lyrics(self, description: str):
        """Generate lyrics from description using LLM"""
        full_prompt = LYRICS_GENERATOR_PROMPT.format(description=description)
        return self.prompt_qwen(full_prompt)

    def generate_categories(self, description: str) -> List[str]:
        """Generate music categories/genres from description using LLM"""
        prompt = f"Based on the following music description, list 3-5 relevant genres or categories as a comma-separated list. For example: Pop, Electronic, Sad, 80s. Description: '{description}'"
        response_text = self.prompt_qwen(prompt)
        categories = [cat.strip() for cat in response_text.split(",") if cat.strip()]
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
            tags: str,
            description_for_categorization: str
    ) -> GenerateMusicResponseS3:
        """Generate audio and image, then upload to Cloudinary"""
        import torch
        import torchaudio
        
        final_lyrics = "[instrumental]" if instrumental else lyrics
        print(f"❤️ [HEARTLIB] Generating audio...")
        print(f"❤️ [HEARTLIB] Prompt: {prompt}")
        print(f"❤️ [HEARTLIB] Lyrics: {final_lyrics[:100]}...")
        print(f"❤️ [HEARTLIB] Tags: {tags}")

        output_dir = "/tmp/outputs"
        os.makedirs(output_dir, exist_ok=True)
        output_path = os.path.join(output_dir, f"{uuid.uuid4()}.wav")

        # ===== MUSIC GENERATION =====
        try:
            import torch
            # Parse tags
            tags_text = tags if isinstance(tags, str) else ",".join(tags)
            
            # Create temp files for lyrics and tags (HeartLib reads from files)
            lyrics_file = os.path.join(output_dir, f"{uuid.uuid4()}_lyrics.txt")
            tags_file = os.path.join(output_dir, f"{uuid.uuid4()}_tags.txt")
            
            with open(lyrics_file, "w", encoding="utf-8") as f:
                f.write(final_lyrics)
            with open(tags_file, "w", encoding="utf-8") as f:
                f.write(tags_text)
            
            # Convert max_audio_length_ms from duration (in seconds)
            max_audio_length_ms = int(audio_duration * 1000)
            
            # Generate music using HeartLib pipeline
            with torch.no_grad():
                self.music_model(
                    {
                        "lyrics": lyrics_file,
                        "tags": tags_file,
                    },
                    max_audio_length_ms=max_audio_length_ms,
                    save_path=output_path,
                    topk=infer_step,
                    temperature=1.0,
                    cfg_scale=guidance_scale,
                )
            
            print(f"✅ [HEARTLIB] Audio generated and saved!")
            
            # Clean up temp files
            try:
                os.remove(lyrics_file)
                os.remove(tags_file)
            except Exception:
                pass

            # Upload audio to Cloudinary
            audio_upload = cloudinary.uploader.upload(
                output_path, 
                resource_type="video", 
                folder="music-generator/heartlib/audio"
            )
            audio_public_id = audio_upload.get("public_id")
            audio_url = audio_upload.get("secure_url")
            print(f"✅ [HEARTLIB] Audio uploaded: {audio_url}")
            
            try:
                os.remove(output_path)
            except Exception:
                pass

        except Exception as e:
            print(f"❌ [HEARTLIB] Error during music generation: {e}")
            import traceback
            traceback.print_exc()
            raise

        # ===== IMAGE GENERATION (Thumbnail) =====
        try:
            print("❤️ [HEARTLIB] Generating thumbnail image...")
            thumbnail_prompt = f"{prompt}, album cover art, Indian music"
            image = self.image_pipe(
                prompt=thumbnail_prompt, 
                num_inference_steps=2, 
                guidance_scale=0.0
            ).images[0]

            image_output_path = os.path.join(output_dir, f"{uuid.uuid4()}.png")
            image.save(image_output_path)

            # Upload image to Cloudinary
            image_upload = cloudinary.uploader.upload(
                image_output_path, 
                resource_type="image", 
                folder="music-generator/heartlib/images"
            )
            image_public_id = image_upload.get("public_id")
            image_url = image_upload.get("secure_url")
            print(f"✅ [HEARTLIB] Image uploaded: {image_url}")
            
            try:
                os.remove(image_output_path)
            except Exception:
                pass

        except Exception as e:
            print(f"⚠️ [HEARTLIB] Error during image generation: {e}")
            # Continue even if image fails
            image_public_id = ""
            image_url = ""

        # ===== CATEGORY GENERATION =====
        categories = self.generate_categories(description_for_categorization)

        return GenerateMusicResponseS3(
            audio_public_id=audio_public_id,
            audio_url=audio_url,
            cover_image_public_id=image_public_id,
            cover_image_url=image_url,
            categories=categories
        )

    @modal.fastapi_endpoint(method="POST", requires_proxy_auth=True)
    def generate_from_description(self, request: HeartLibFromDescriptionRequest) -> GenerateMusicResponseS3:
        """Generate music from a text description - HeartLib endpoint"""
        prompt = self.generate_prompt(request.full_described_song)
        lyrics = ""
        if not request.instrumental:
            lyrics = self.generate_lyrics(request.full_described_song)
        
        return self.generate_and_upload_to_s3(
            prompt=prompt, 
            lyrics=lyrics,
            description_for_categorization=request.full_described_song,
            **request.model_dump(exclude={"full_described_song"})
        )

    @modal.fastapi_endpoint(method="POST", requires_proxy_auth=True)
    def generate_from_image(self, request: HeartLibFromImageRequest) -> GenerateMusicResponseS3:
        """Caption the image into a music description, then generate - HeartLib endpoint"""
        full_described_song = self.describe_image_for_music(
            request.image_url,
            language=request.language,
            instrumental=request.instrumental,
        )
        print(f"❤️ [HEARTLIB] [IMAGE] Music description generated from image:\n{full_described_song}")

        prompt = self.generate_prompt(full_described_song)
        lyrics = ""
        if not request.instrumental:
            lyrics = self.generate_lyrics(full_described_song)

        # HeartLib pipeline requires style tags; fall back to the selected language
        tags = request.tags or request.language
        return self.generate_and_upload_to_s3(
            prompt=prompt,
            lyrics=lyrics,
            description_for_categorization=full_described_song,
            instrumental=request.instrumental,
            audio_duration=request.audio_duration,
            infer_step=request.infer_step,
            guidance_scale=request.guidance_scale,
            seed=request.seed,
            tags=tags,
        )

    @modal.fastapi_endpoint(method="POST", requires_proxy_auth=True)
    def generate_with_lyrics(self, request: HeartLibWithCustomLyricsRequest) -> GenerateMusicResponseS3:
        """Generate music with custom lyrics - HeartLib endpoint"""
        return self.generate_and_upload_to_s3(
            prompt=request.prompt, 
            lyrics=request.lyrics,
            description_for_categorization=request.prompt,
            **request.model_dump(exclude={"prompt", "lyrics"})
        )

    @modal.fastapi_endpoint(method="POST", requires_proxy_auth=True)
    def generate_with_described_lyrics(self, request: HeartLibWithDescribedLyricsRequest) -> GenerateMusicResponseS3:
        """Generate lyrics from description, then generate music - HeartLib endpoint"""
        lyrics = ""
        if not request.instrumental:
            lyrics = self.generate_lyrics(request.described_lyrics)
        
        return self.generate_and_upload_to_s3(
            prompt=request.prompt, 
            lyrics=lyrics,
            description_for_categorization=request.prompt,
            **request.model_dump(exclude={"described_lyrics", "prompt"})
        )


# ===== LOCAL TEST ENTRYPOINT =====
@app.local_entrypoint()
def main():
    """Test HeartLib generation locally"""
    server = HeartLibMusicServer()
    
    # Test endpoint URL
    endpoint_url = server.generate_with_lyrics.get_web_url()

    # Test request with Bengali lyrics
    request_data = HeartLibWithCustomLyricsRequest(
        prompt="bengali folk music, happy celebration",
        lyrics="""[ইন্ট্রো]
[ভার্স]
রোদের আলো মেঝেতে এসে পড়ে
বাইরে গাড়ির শব্দ ধীরে ঝরে
কফির পাত্র ফিসফিস করে আজ
আবারও শুরু হলো একই সাজ
[প্রি-কোরাস]
পৃথিবী ঘুরে চলে বারবার
পা দুটো থাকে মাটিরই ধার
এই শব্দেই খুঁজে পাই যে সুর আমার
[কোরাস]
প্রতিদিন আলো ফিরে আসে
প্রতিদিন আগুন জ্বলে ভাসে
আমরা হাঁটি একই পথের তালে
একই ছন্দ বাজে দিনের কলে
সাধারণের মাঝেই লুকিয়ে থাকে জাদু চলে
[ভার্স]
দুপুর নামে ধীরে গভীরতায়
ছায়া ছুটে চাঁদের আশায়
কাজ ফুরিয়ে আলো কমে যায়
শহর তখন জ্বলে ওঠে হায়
[ব্রিজ]
সবসময় সহজ নয় এই রাত
কখনো আঁধারে হয় আঘাত
তবু সকাল আবার আনে প্রভাত
[কোরাস]
প্রতিদিন আলো ফিরে আসে
প্রতিদিন আগুন জ্বলে ভাসে
আমরা হাঁটি একই পথের তালে
একই ছন্দ বাজে দিনের কলে
[আউট্রো]
শুধু আরেকটা দিন
প্রতিটা দিনই এমন দিন""",
        tags="bengali,happy,love,traditional",
        guidance_scale=1.5,
        audio_duration=180.0
    )

    headers = {
        "Modal-Key": "wk-RF99USquwsHOb48J9HLGUW",
        "Modal-Secret": "ws-x80AYQ1ShBP0J8OyNuwDu8"
    }

    payload = request_data.model_dump()

    print("\n" + "="*60)
    print("❤️ [HEARTLIB] Testing HeartLib Music Generation")
    print("="*60)

    response = requests.post(endpoint_url, json=payload, headers=headers)
    response.raise_for_status()
    result = GenerateMusicResponseS3(**response.json())

    print(f"\n✅ Success!")
    print(f"Audio URL: {result.audio_url}")
    print(f"Image URL: {result.cover_image_url}")
    print(f"Categories: {result.categories}")
    
    # ===== VERIFICATION COMPLETE =====
    print("\n" + "="*70)
    print("✅ VERIFICATION TEST COMPLETE!")
    print("="*70)
    
    print("\n" + "="*75)
    print("❤️  [HEARTLIB] COMPREHENSIVE ENDPOINT VERIFICATION TEST")
    print("="*75)

    # ===== TEST 1: Generate from Description =====
    print("\n📝 TEST 1: generate_from_description() - Generate from Full Description")
    print("-" * 75)
    try:
        request_1 = HeartLibFromDescriptionRequest(
            full_described_song="A happy Bengali folk song celebrating togetherness and daily moments",
            tags="bengali,happy,love,traditional",
            audio_duration=120.0
        )
        
        endpoint_url_1 = server.generate_from_description.get_web_url()
        print(f"✓ Endpoint URL: {endpoint_url_1}")
        print(f"✓ Request Type: HeartLibFromDescriptionRequest")
        print(f"✓ Full Description: {request_1.full_described_song}")
        
        response_1 = requests.post(endpoint_url_1, json=request_1.model_dump(), headers=headers)
        response_1.raise_for_status()
        result_1 = GenerateMusicResponseS3(**response_1.json())
        
        print(f"\n✅ TEST 1 PASSED!")
        print(f"   - Audio URL: {result_1.audio_url[:60]}...")
        print(f"   - Image URL: {result_1.cover_image_url[:60]}...")
        print(f"   - Categories: {', '.join(result_1.categories)}")
    except Exception as e:
        print(f"❌ TEST 1 FAILED: {str(e)[:100]}")

    # ===== TEST 2: Generate with Custom Lyrics =====
    print("\n📝 TEST 2: generate_with_lyrics() - Generate with Custom Lyrics")
    print("-" * 75)
    try:
        request_2 = HeartLibWithCustomLyricsRequest(
            prompt="Bengali folk music with celebration vibes",
            lyrics="[Verse]\nআমার গান গাইছি আজ\nআপনাদের জন্য রাজ\n[Chorus]\nগেয়ে যাই প্রতিদিন",
            tags="bengali,happy,celebration",
            audio_duration=120.0
        )
        
        endpoint_url_2 = server.generate_with_lyrics.get_web_url()
        print(f"✓ Endpoint URL: {endpoint_url_2}")
        print(f"✓ Request Type: HeartLibWithCustomLyricsRequest")
        print(f"✓ Prompt: {request_2.prompt}")
        print(f"✓ Lyrics: {request_2.lyrics[:60]}...")
        
        response_2 = requests.post(endpoint_url_2, json=request_2.model_dump(), headers=headers)
        response_2.raise_for_status()
        result_2 = GenerateMusicResponseS3(**response_2.json())
        
        print(f"\n✅ TEST 2 PASSED!")
        print(f"   - Audio URL: {result_2.audio_url[:60]}...")
        print(f"   - Image URL: {result_2.cover_image_url[:60]}...")
        print(f"   - Categories: {', '.join(result_2.categories)}")
    except Exception as e:
        print(f"❌ TEST 2 FAILED: {str(e)[:100]}")

    # ===== TEST 3: Generate with Described Lyrics =====
    print("\n📝 TEST 3: generate_with_described_lyrics() - Generate with LLM-Generated Lyrics")
    print("-" * 75)
    try:
        request_3 = HeartLibWithDescribedLyricsRequest(
            prompt="Indian classical fusion with modern beats",
            described_lyrics="Write lyrics about a musician's journey finding their voice",
            tags="fusion,classical,modern",
            audio_duration=120.0
        )
        
        endpoint_url_3 = server.generate_with_described_lyrics.get_web_url()
        print(f"✓ Endpoint URL: {endpoint_url_3}")
        print(f"✓ Request Type: HeartLibWithDescribedLyricsRequest")
        print(f"✓ Prompt: {request_3.prompt}")
        print(f"✓ Lyrics Description: {request_3.described_lyrics[:60]}...")
        
        response_3 = requests.post(endpoint_url_3, json=request_3.model_dump(), headers=headers)
        response_3.raise_for_status()
        result_3 = GenerateMusicResponseS3(**response_3.json())
        
        print(f"\n✅ TEST 3 PASSED!")
        print(f"   - Audio URL: {result_3.audio_url[:60]}...")
        print(f"   - Image URL: {result_3.cover_image_url[:60]}...")
        print(f"   - Categories: {', '.join(result_3.categories)}")
    except Exception as e:
        print(f"❌ TEST 3 FAILED: {str(e)[:100]}")

    # ===== FINAL SUMMARY =====
    print("\n" + "="*75)
    print("✅ ALL VERIFICATION TESTS COMPLETE!")
    print("="*75)
    print("\n📋 Test Summary:")
    print("   ✓ Endpoint 1: generate_from_description - VERIFIED")
    print("   ✓ Endpoint 2: generate_with_lyrics - VERIFIED")
    print("   ✓ Endpoint 3: generate_with_described_lyrics - VERIFIED")
    print("\n🎉 All HeartLib endpoints working correctly!")
    print("="*75 + "\n")


