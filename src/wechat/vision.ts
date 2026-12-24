/**
 * Vision preprocessing: call Qwen/DashScope to analyze images
 * before feeding the text description to DeepSeek.
 */

import { readFileSync } from 'node:fs';
import { logger } from '../logger.js';

interface VisionConfig {
  provider: string;       // "qwen" | "doubao" | "openai" | "zhipu"
  apiKey: string;
  baseUrl: string;
  model: string;
  fallbackModel?: string;
}

function getVisionConfig(): VisionConfig | null {
  const provider = process.env.VISION_PROVIDER || 'qwen';

  if (provider === 'qwen') {
    const apiKey = process.env.DASHSCOPE_API_KEY || '';
    if (!apiKey) return null;
    return {
      provider: 'qwen',
      apiKey,
      baseUrl: process.env.DASHSCOPE_BASE_URL || 'https://dashscope.aliyuncs.com/compatible-mode/v1',
      model: process.env.QWEN_MODEL || 'qwen-vl-max',
    };
  }

  if (provider === 'doubao') {
    const apiKey = process.env.DOUBAO_API_KEY || '';
    if (!apiKey) return null;
    return {
      provider: 'doubao',
      apiKey,
      baseUrl: process.env.DOUBAO_BASE_URL || 'https://ark.cn-beijing.volces.com/api/v3',
      model: process.env.DOUBAO_MODEL || 'doubao-seed-2-0-lite-260215',
    };
  }

  if (provider === 'openai') {
    const apiKey = process.env.OPENAI_API_KEY || '';
    if (!apiKey) return null;
    return {
      provider: 'openai',
      apiKey,
      baseUrl: process.env.OPENAI_BASE_URL || 'https://api.openai.com/v1',
      model: process.env.OPENAI_MODEL || process.env.VISION_MODEL || 'gpt-4o',
      fallbackModel: process.env.OPENAI_FALLBACK_MODEL,
    };
  }

  if (provider === 'zhipu') {
    const apiKey = process.env.ZHIPU_API_KEY || '';
    if (!apiKey) return null;
    return {
      provider: 'zhipu',
      apiKey,
      baseUrl: process.env.ZHIPU_BASE_URL || 'https://open.bigmodel.cn/api/paas/v4',
      model: process.env.ZHIPU_MODEL || 'glm-4.6v-flash',
      // 免费模型高峰期会 429，自动回退到稳定可用的 4V-Flash
      fallbackModel: process.env.ZHIPU_FALLBACK_MODEL || 'glm-4v-flash',
    };
  }

  return null;
}

function getMimeType(filePath: string): string {
  const ext = filePath.split('.').pop()?.toLowerCase() || '';
  const mimeMap: Record<string, string> = {
    png: 'image/png',
    jpg: 'image/jpeg',
    jpeg: 'image/jpeg',
    webp: 'image/webp',
    gif: 'image/gif',
    bmp: 'image/bmp',
    svg: 'image/svg+xml',
    ico: 'image/x-icon',
  };
  return mimeMap[ext] || 'image/png';
}

/**
 * Analyze an image using the configured vision model.
 * Returns a text description, or null on failure.
 */
export async function analyzeImage(filePath: string, userPrompt: string): Promise<string | null> {
  const config = getVisionConfig();
  if (!config) {
    logger.warn('Vision preprocessing skipped: no API key configured');
    return null;
  }

  try {
    const imageData = readFileSync(filePath);
    const base64 = imageData.toString('base64');
    const mime = getMimeType(filePath);
    const dataUri = `data:${mime};base64,${base64}`;

    const callModel = async (model: string) => {
      const body = {
        model,
        messages: [
          {
            role: 'user' as const,
            content: [
              { type: 'image_url', image_url: { url: dataUri } },
              { type: 'text', text: '请尽可能详细地描述这张图片的内容。' + (userPrompt ? `\n用户的问题: ${userPrompt}` : '') },
            ],
          },
        ],
        // GLM-4V-Flash 的 max_tokens 上限是 1024；其他模型用 4096
        max_tokens: config.provider === 'zhipu' ? 1024 : 4096,
        temperature: 0,
      };

      logger.info('Calling vision API', { provider: config.provider, model, filePath, size: imageData.length });

      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 120_000);
      try {
        const res = await fetch(`${config.baseUrl}/chat/completions`, {
          method: 'POST',
          headers: {
            'Authorization': `Bearer ${config.apiKey}`,
            'Content-Type': 'application/json',
          },
          body: JSON.stringify(body),
          signal: controller.signal,
        });
        const errText = res.ok ? '' : await res.text();
        const data = res.ok ? (await res.json()) as any : null;
        return { ok: res.ok, status: res.status, errText, text: data?.choices?.[0]?.message?.content || '' };
      } finally {
        clearTimeout(timer);
      }
    };

    let result = await callModel(config.model);
    // 免费模型高峰期 429 / 服务端错误时，自动回退到备用模型
    if (!result.ok && config.fallbackModel && config.fallbackModel !== config.model &&
        (result.status === 429 || result.status >= 500)) {
      logger.warn('Vision primary model unavailable, falling back', { primary: config.model, fallback: config.fallbackModel, status: result.status });
      result = await callModel(config.fallbackModel);
    }

    if (!result.ok) {
      logger.error('Vision API error', { status: result.status, body: result.errText.slice(0, 500) });
      return null;
    }

    logger.info('Vision API success', { textLength: result.text.length });
    return result.text || null;
  } catch (err: any) {
    if (err.name === 'AbortError') {
      logger.warn('Vision API timed out after 120s');
    } else {
      logger.error('Vision API exception', { error: err.message });
    }
    return null;
  }
}
