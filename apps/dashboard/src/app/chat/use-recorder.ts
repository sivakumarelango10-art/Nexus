"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { microphoneProblem, transcribe, type DictationTarget } from "@/lib/voice";

export type RecorderPhase = "idle" | "starting" | "recording" | "writing";

const TYPES = ["audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/mp4"];

/** Records one message and turns it into text. `target` is null when the message may not leave
 *  this PC; it is read again when the recording ends, because the owner may have switched to a
 *  private conversation meanwhile, and then the recording is thrown away. */
export function useRecorder({ target, maxSeconds, onText, onProblem }: {
  target: DictationTarget | null; maxSeconds: number; onText: (text: string) => void;
  onProblem: (text: string | null) => void }) {
  const [phase, setPhase] = useState<RecorderPhase>("idle");
  const [seconds, setSeconds] = useState(0);
  const latest = useRef({ target, onText, onProblem });
  useEffect(() => { latest.current = { target, onText, onProblem }; });
  const run = useRef<{ abort: AbortController; finish: () => void } | null>(null);

  const cancel = useCallback(() => {
    run.current?.abort.abort();
    run.current = null;
    setPhase("idle");
  }, []);
  useEffect(() => () => run.current?.abort.abort(), []);

  const start = useCallback(async () => {
    if (run.current) return;
    const abort = new AbortController();
    const { signal } = abort;
    const current = { abort, finish: () => {} };
    run.current = current;
    latest.current.onProblem(null);
    setSeconds(0);
    setPhase("starting");
    try {
      if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
        throw new Error("This browser cannot record here. Open NEXUS on localhost or over HTTPS.");
      }
      const stream = await navigator.mediaDevices.getUserMedia({ audio: {
        echoCancellation: true, noiseSuppression: true, channelCount: 1 } }).catch((err: unknown) => {
        throw new Error(microphoneProblem(err));
      });
      const release = () => stream.getTracks().forEach((t) => t.stop()); // the browser's red dot
      if (signal.aborted) { release(); return; }
      const audio = await new Promise<Blob>((resolve, reject) => {
        const chunks: Blob[] = [];
        const mimeType = TYPES.find((t) => MediaRecorder.isTypeSupported(t));
        const recorder = new MediaRecorder(stream, { ...(mimeType ? { mimeType } : {}),
          audioBitsPerSecond: 48_000 });
        const began = performance.now();
        const timer = setInterval(() => {
          const passed = Math.floor((performance.now() - began) / 1000);
          setSeconds(passed);
          if (passed >= maxSeconds - 1) current.finish(); // stay inside the provider's limit
        }, 250);
        const end = () => { clearInterval(timer); release(); };
        current.finish = () => { if (recorder.state !== "inactive") recorder.stop(); };
        recorder.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
        recorder.onstop = () => { end();
          resolve(new Blob(chunks, { type: (recorder.mimeType || "audio/webm").split(";")[0] })); };
        recorder.onerror = () => { end(); reject(new Error("The recording stopped unexpectedly.")); };
        signal.addEventListener("abort", () => { current.finish(); end(); reject(signal.reason); });
        recorder.start();
        setPhase("recording");
      });
      setPhase("writing");
      const to = latest.current.target;
      if (!to) throw new Error("The recording was thrown away, because this conversation stays on this PC.");
      const text = await transcribe(audio, to, signal);
      if (!signal.aborted) latest.current.onText(text);
    } catch (err) {
      if (!signal.aborted) latest.current.onProblem((err as Error).message);
    } finally {
      if (run.current === current) {
        run.current = null;
        setPhase("idle");
      }
    }
  }, [maxSeconds]);

  const stop = useCallback(() => run.current?.finish(), []);
  return { phase, seconds, start, stop, cancel };
}
