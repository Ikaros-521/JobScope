// 模拟面试语音能力 Hook：TTS 播放/缓存（输出侧）+ 麦克风录音/ASR 转写（输入侧）。
import { useCallback, useEffect, useRef, useState } from "react";
import { getAsrStatus, synthesizeTts, transcribeAsrAudio } from "../api";
import { toast } from "../toast";

const VOICE_MODE_KEY = "jobscope-interview-voice-mode";
const AUTO_SEND_KEY = "jobscope-interview-voice-autosend";

function readFlag(key: string): boolean {
  try {
    return localStorage.getItem(key) === "1";
  } catch {
    return false;
  }
}

function writeFlag(key: string, value: boolean) {
  try {
    localStorage.setItem(key, value ? "1" : "0");
  } catch {
    /* 隐私模式存储受限时忽略 */
  }
}

export function useVoicePreferences() {
  const [voiceMode, setVoiceModeState] = useState(() => readFlag(VOICE_MODE_KEY));
  const [autoSend, setAutoSendState] = useState(() => readFlag(AUTO_SEND_KEY));

  const setVoiceMode = useCallback((next: boolean) => {
    setVoiceModeState(next);
    writeFlag(VOICE_MODE_KEY, next);
  }, []);

  const setAutoSend = useCallback((next: boolean) => {
    setAutoSendState(next);
    writeFlag(AUTO_SEND_KEY, next);
  }, []);

  return { voiceMode, setVoiceMode, autoSend, setAutoSend };
}

export function useTtsPlayer({
  engine,
  voice,
  rate,
  onOpenSystemSettings,
}: {
  engine: "edge-tts";
  voice: string;
  rate: string;
  onOpenSystemSettings: () => void;
}) {
  const [loadingId, setLoadingId] = useState("");
  const [playingId, setPlayingId] = useState("");
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const cacheRef = useRef<Map<string, string>>(new Map());
  const requestSeqRef = useRef(0);

  const stop = useCallback(() => {
    requestSeqRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    if (audioRef.current) {
      audioRef.current.onended = null;
      audioRef.current.onerror = null;
      audioRef.current.pause();
      audioRef.current.src = "";
      audioRef.current = null;
    }
    setLoadingId("");
    setPlayingId("");
  }, []);

  // 组件卸载时释放所有 Blob URL 与播放器资源。
  useEffect(() => {
    const cache = cacheRef.current;
    return () => {
      stop();
      cache.forEach((url) => URL.revokeObjectURL(url));
      cache.clear();
    };
  }, [stop]);

  const playUrl = useCallback(
    async (messageId: string, url: string, seq: number) => {
      if (requestSeqRef.current !== seq) return;
      const audio = new Audio(url);
      audioRef.current = audio;
      audio.onended = () => {
        if (audioRef.current === audio) {
          audioRef.current = null;
          setPlayingId("");
        }
      };
      audio.onerror = () => {
        if (audioRef.current === audio) {
          audioRef.current = null;
          setPlayingId("");
          toast("音频播放失败，请重试", "error");
        }
      };
      try {
        await audio.play();
        if (requestSeqRef.current === seq) {
          setLoadingId("");
          setPlayingId(messageId);
        } else {
          audio.pause();
        }
      } catch (err) {
        if (requestSeqRef.current !== seq) return;
        audioRef.current = null;
        setLoadingId("");
        setPlayingId("");
        const message = (err as Error)?.name === "NotAllowedError"
          ? "浏览器阻止了自动播放，请点击消息旁的播放按钮收听"
          : (err as Error)?.message || "音频播放失败";
        toast(message, "notice");
      }
    },
    [],
  );

  const playMessage = useCallback(
    async (messageId: string, text: string) => {
      if (!text.trim()) return;
      if (playingId === messageId || loadingId === messageId) {
        stop();
        return;
      }
      stop();
      const seq = requestSeqRef.current;
      const cacheKey = `${messageId}::${engine}::${voice}::${rate}`;
      const cached = cacheRef.current.get(cacheKey);
      if (cached) {
        await playUrl(messageId, cached, seq);
        return;
      }
      const controller = new AbortController();
      abortRef.current = controller;
      setLoadingId(messageId);
      try {
        const blob = await synthesizeTts(
          { text, engine, voice, rate },
          controller.signal,
        );
        if (controller.signal.aborted || requestSeqRef.current !== seq) return;
        const url = URL.createObjectURL(blob);
        cacheRef.current.set(cacheKey, url);
        await playUrl(messageId, url, seq);
      } catch (err) {
        if ((err as Error).name === "AbortError" || requestSeqRef.current !== seq) {
          return;
        }
        setLoadingId("");
        setPlayingId("");
        const msg = (err as Error).message || "语音合成失败";
        toast(
          msg,
          "error",
          false,
          msg.includes("安装") ? { label: "去设置", onClick: onOpenSystemSettings } : undefined,
        );
      } finally {
        if (abortRef.current === controller) {
          abortRef.current = null;
        }
      }
    },
    [engine, voice, rate, playingId, loadingId, stop, playUrl, onOpenSystemSettings],
  );

  return { loadingId, playingId, playMessage, stop };
}

function pickRecorderFormat(): { mimeType?: string; ext: string } {
  if (typeof MediaRecorder === "undefined") return { ext: "webm" };
  const candidates: [string, string][] = [
    ["audio/webm;codecs=opus", "webm"],
    ["audio/webm", "webm"],
    ["audio/ogg;codecs=opus", "ogg"],
    ["audio/mp4", "mp4"],
  ];
  for (const [mimeType, ext] of candidates) {
    if (MediaRecorder.isTypeSupported(mimeType)) {
      return { mimeType, ext };
    }
  }
  return { ext: "webm" };
}

export function useVoiceRecorder({
  onBeforeStart,
  onTranscribed,
  onOpenSystemSettings,
}: {
  onBeforeStart?: () => void;
  onTranscribed: (text: string) => void;
  onOpenSystemSettings: () => void;
}) {
  const [status, setStatus] = useState<"idle" | "recording" | "transcribing">("idle");
  const [elapsedSec, setElapsedSec] = useState(0);
  const [level, setLevel] = useState(0);
  const [asrInstalled, setAsrInstalled] = useState<boolean | null>(null);

  const recorderRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const rafRef = useRef<number>(0);
  const timerRef = useRef<number>(0);
  const chunksRef = useRef<Blob[]>([]);
  const extRef = useRef("webm");
  const modeRef = useRef<"finish" | "cancel">("finish");

  useEffect(() => {
    let active = true;
    getAsrStatus()
      .then((res) => {
        if (active) setAsrInstalled(res.installed);
      })
      .catch(() => {
        /* 探测失败不阻塞面板 */
      });
    return () => {
      active = false;
    };
  }, []);

  const cleanupMedia = useCallback(() => {
    if (timerRef.current) {
      window.clearInterval(timerRef.current);
      timerRef.current = 0;
    }
    if (rafRef.current) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = 0;
    }
    if (audioCtxRef.current) {
      void audioCtxRef.current.close().catch(() => {});
      audioCtxRef.current = null;
    }
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((track) => track.stop());
      streamRef.current = null;
    }
    recorderRef.current = null;
    setLevel(0);
  }, []);

  useEffect(() => cleanupMedia, [cleanupMedia]);

  const startRecording = useCallback(async () => {
    if (status !== "idle") return;
    // 先核对 ASR 是否就绪，避免用户录完一段才发现未安装依赖。
    let installed = asrInstalled;
    if (installed !== true) {
      try {
        const res = await getAsrStatus();
        installed = res.installed;
        setAsrInstalled(res.installed);
      } catch {
        /* 探测失败放行到录音，由提交接口兜底报错 */
      }
    }
    if (installed === false) {
      toast(
        "尚未安装本地语音识别（ASR），请先前往设置中心一键安装 faster-whisper。",
        "notice",
        false,
        { label: "前往设置", onClick: onOpenSystemSettings },
      );
      return;
    }
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
      toast("当前浏览器环境不支持麦克风录音", "error");
      return;
    }
    onBeforeStart?.();
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      streamRef.current = stream;
      const format = pickRecorderFormat();
      extRef.current = format.ext;
      const recorder = format.mimeType
        ? new MediaRecorder(stream, { mimeType: format.mimeType })
        : new MediaRecorder(stream);
      chunksRef.current = [];
      modeRef.current = "finish";

      recorder.ondataavailable = (event) => {
        if (event.data && event.data.size > 0) {
          chunksRef.current.push(event.data);
        }
      };

      recorder.onstop = async () => {
        const chunks = chunksRef.current;
        const action = modeRef.current;
        const ext = extRef.current;
        chunksRef.current = [];
        cleanupMedia();
        if (action === "cancel") {
          setStatus("idle");
          return;
        }
        const blob = new Blob(chunks, {
          type: recorder.mimeType || `audio/${ext}`,
        });
        if (blob.size < 64) {
          setStatus("idle");
          toast("录音过短，请再试一次", "notice");
          return;
        }
        setStatus("transcribing");
        try {
          const result = await transcribeAsrAudio(blob, ext);
          const text = (result.text || "").trim();
          if (!text) {
            toast("未识别出有效语音，请靠近麦克风重试", "notice");
          } else {
            onTranscribed(text);
          }
        } catch (err) {
          const msg = (err as Error).message || "语音识别失败";
          toast(
            msg,
            "error",
            false,
            msg.includes("安装") ? { label: "去设置", onClick: onOpenSystemSettings } : undefined,
          );
        } finally {
          setStatus("idle");
        }
      };

      // 实时音量采样（仅用于麦克风呼吸波纹指示）。
      try {
        const ctx = new AudioContext();
        audioCtxRef.current = ctx;
        const source = ctx.createMediaStreamSource(stream);
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 256;
        source.connect(analyser);
        const data = new Uint8Array(analyser.frequencyBinCount);
        const tickLevel = () => {
          analyser.getByteTimeDomainData(data);
          let sum = 0;
          for (let i = 0; i < data.length; i += 1) {
            const v = (data[i] - 128) / 128;
            sum += v * v;
          }
          const rms = Math.sqrt(sum / data.length);
          setLevel(Math.min(1, rms * 3.5));
          rafRef.current = requestAnimationFrame(tickLevel);
        };
        rafRef.current = requestAnimationFrame(tickLevel);
      } catch {
        /* AudioContext 不可用时不影响核心录音 */
      }

      recorderRef.current = recorder;
      recorder.start(250);
      setElapsedSec(0);
      setStatus("recording");
      timerRef.current = window.setInterval(() => {
        setElapsedSec((prev) => prev + 1);
      }, 1000);
    } catch (err) {
      cleanupMedia();
      setStatus("idle");
      const name = (err as Error)?.name;
      const msg =
        name === "NotAllowedError" || name === "PermissionDeniedError"
          ? "未获得麦克风权限，请在浏览器地址栏允许访问麦克风"
          : name === "NotFoundError"
            ? "未检测到可用的麦克风设备"
            : (err as Error)?.message || "无法启动录音";
      toast(msg, "error");
    }
  }, [status, asrInstalled, onBeforeStart, onTranscribed, onOpenSystemSettings, cleanupMedia]);

  const stopRecording = useCallback(() => {
    if (status !== "recording" || !recorderRef.current) return;
    modeRef.current = "finish";
    recorderRef.current.stop();
  }, [status]);

  const cancelRecording = useCallback(() => {
    if (status !== "recording" || !recorderRef.current) return;
    modeRef.current = "cancel";
    recorderRef.current.stop();
  }, [status]);

  return {
    status,
    elapsedSec,
    level,
    startRecording,
    stopRecording,
    cancelRecording,
  };
}
