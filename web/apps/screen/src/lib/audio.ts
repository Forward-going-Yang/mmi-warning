/** 线索音频播放：后端代理边缘片段，错误体为 {error:{code,message}}。 */

/** 线索音频接口路径（portal 代理边缘 /v1/clips/<clip_ref>）。 */
export function audioUrl(clueId: string): string {
  return "/api/clues/" + encodeURIComponent(clueId) + "/audio";
}

/** 播放失败错误码 -> 大屏可读文案（区分已过期 / 不可用 / 无音频）。 */
const AUDIO_ERROR_TEXT: Record<string, string> = {
  E_NO_AUDIO: "该线索没有音频片段",
  E_AUDIO_NOT_FOUND: "音频不存在或已过期（保留 7 天）",
  E_AUDIO_EXPIRED: "音频已过期（仅保留 7 天）",
  E_AUDIO_UNAVAILABLE: "音频服务暂不可用，请稍后重试",
};

export function audioErrorText(code: string, fallback: string): string {
  return AUDIO_ERROR_TEXT[code] ?? fallback;
}

/**
 * Audio 对象 onerror 不带 HTTP 状态；失败后再请求一次拿 JSON 错误体，
 * 从而区分「已过期」与「服务不可用」。
 */
export async function describeAudioPlaybackError(clueId: string): Promise<string> {
  try {
    const res = await fetch(audioUrl(clueId), {
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
    if (res.ok) return "音频播放失败，请重试";
    let code = "";
    let message = "";
    try {
      const payload = (await res.json()) as {
        error?: { code?: string; message?: string };
      };
      code = payload?.error?.code ?? "";
      message = payload?.error?.message ?? "";
    } catch {
      /* 非 JSON 错误体：退回状态码 */
    }
    if (code) {
      return audioErrorText(code, message || "音频加载失败（HTTP " + res.status + "）");
    }
    return message || "音频加载失败（HTTP " + res.status + "）";
  } catch {
    return "音频服务不可达，请检查网络或稍后重试";
  }
}
