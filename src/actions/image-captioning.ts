"use server";

import { headers } from "next/headers";
import { redirect } from "next/navigation";
import { z } from "zod";
import { env } from "~/env";
import { auth } from "~/lib/auth";

const captionResponseSchema = z.object({
  choices: z.array(
    z.object({
      message: z.object({
        content: z.string(),
      }),
    }),
  ),
});

const captionRequestSchema = z.object({
  imageUrl: z.string().url(),
  language: z.enum(["english", "bengali", "hindi"]),
});

export async function captionImageForMusic(
  imageUrl: string,
  language: "english" | "bengali" | "hindi",
) {
  const session = await auth.api.getSession({ headers: await headers() });
  if (!session) redirect("/auth/sign-in");

  const parsedRequest = captionRequestSchema.safeParse({
    imageUrl,
    language,
  });
  if (!parsedRequest.success) {
    throw new Error("Provide a valid image, VLM API key, and language.");
  }
  const request = parsedRequest.data;

  const baseUrl = env.IMAGE_CAPTION_BASE_URL?.replace(/\/+$/, "");
  const model = env.IMAGE_CAPTION_MODEL?.trim();
  const apiKey = env.IMAGE_CAPTION_API_KEY?.trim();
  if (!baseUrl || !model || !apiKey) {
    throw new Error(
      "Image captioning is not configured. Set IMAGE_CAPTION_BASE_URL, IMAGE_CAPTION_MODEL, and IMAGE_CAPTION_API_KEY on the server.",
    );
  }

  const parsedBaseUrl = new URL(baseUrl);
  const isLocalDevelopmentEndpoint =
    env.NODE_ENV !== "production" &&
    ["localhost", "127.0.0.1", "[::1]"].includes(parsedBaseUrl.hostname);
  if (parsedBaseUrl.protocol !== "https:" && !isLocalDevelopmentEndpoint) {
    throw new Error("The VLM endpoint must use HTTPS.");
  }

  const parsedImageUrl = new URL(request.imageUrl);
  const cloudinaryImagePath = `/${env.CLOUDINARY_CLOUD_NAME}/image/upload/`;
  if (
    parsedImageUrl.protocol !== "https:" ||
    parsedImageUrl.hostname !== "res.cloudinary.com" ||
    !parsedImageUrl.pathname.startsWith(cloudinaryImagePath)
  ) {
    throw new Error("Please upload an image before generating music.");
  }

  const response = await fetch(`${baseUrl}/chat/completions`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${apiKey}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model,
      messages: [
        {
          role: "system",
          content:
            "You are a music director. Turn the provided image into a concise music-generation prompt. Describe only the music it evokes: mood, genre, instrumentation, rhythm, energy, and vocal style when relevant. Do not describe the image literally. Return only the prompt, with no markdown.",
        },
        {
          role: "user",
          content: [
            {
              type: "text",
              text: `Create a music-generation prompt inspired by this image. If vocals are appropriate, write lyrics in ${request.language}.`,
            },
            {
              type: "image_url",
              image_url: { url: parsedImageUrl.toString() },
            },
          ],
        },
      ],
    }),
    signal: AbortSignal.timeout(60_000),
  });

  if (!response.ok) {
    throw new Error(
      `Image captioning failed: the VLM returned HTTP ${response.status}. Check the API key, model, and endpoint configuration.`,
    );
  }

  const parsedResponse = captionResponseSchema.safeParse(await response.json());
  const caption = parsedResponse.success
    ? parsedResponse.data.choices[0]?.message.content.trim()
    : undefined;

  if (!caption) {
    throw new Error("The VLM returned no usable music caption.");
  }

  return caption;
}
