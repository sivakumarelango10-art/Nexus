"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { deviceVoice, languageName, speechPart, speechPlan, type SpeechPlan } from "@/lib/voice";

/** Settles when the sound ends, fails, or the owner stops it. */
function untilDone(signal: AbortSignal, begin: (done: () => void, fail: (err: Error) => void) => void,
  end: () => void): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    if (signal.aborted) { reject(signal.reason); return; }
    signal.addEventListener("abort", () => { end(); reject(signal.reason); }, { once: true });
    begin(resolve, reject);
  });
}

async function play(blob: Blob, signal: AbortSignal) {
  const url = URL.createObjectURL(blob);
  const audio = new Audio(url);
  try {
    await untilDone(signal, (done, fail) => {
      audio.onended = done;
      audio.onerror = () => fail(new Error("The sound could not be played."));
      audio.play().catch((err: Error) => fail(new Error(err.name === "NotAllowedError"
        ? "The browser blocked the sound. Press Read aloud." : "The sound could not be played.")));
    }, () => audio.pause());
  } finally {
    URL.revokeObjectURL(url);
  }
}

/** Browsers load their voice list late the first time. */
async function installedVoices(): Promise<SpeechSynthesisVoice[]> {
  const now = window.speechSynthesis.getVoices();
  if (now.length) return now;
  await new Promise<void>((resolve) => {
    window.speechSynthesis.addEventListener("voiceschanged", () => resolve(), { once: true });
    setTimeout(resolve, 1500);
  });
  return window.speechSynthesis.getVoices();
}

async function readOnDevice(plan: SpeechPlan, from: number, signal: AbortSignal) {
  if (!("speechSynthesis" in window)) throw new Error("This browser cannot read aloud.");
  const voice = deviceVoice(await installedVoices(), plan.language);
  if (!voice) {
    throw new Error(`No ${languageName(plan.language)} voice is installed on this PC. Add one in Windows Settings, under Time & language, Speech.`);
  }
  for (const text of plan.parts.slice(from)) {
    await untilDone(signal, (done, fail) => {
      const words = new SpeechSynthesisUtterance(text);
      words.voice = voice;
      words.lang = voice.lang;
      words.onend = () => done();
      words.onerror = () => fail(new Error("This PC's voice stopped unexpectedly."));
      window.speechSynthesis.speak(words);
    }, () => window.speechSynthesis.cancel());
  }
}

async function readWithSarvam(plan: SpeechPlan, signal: AbortSignal,
  onFallback: (reason: string) => void) {
  const fetchPart = (i: number) => {
    const part = speechPart(plan.message_id, i, signal);
    part.catch(() => {}); // awaited below; a stop in between must not count as unhandled
    return part;
  };
  let next = fetchPart(0);
  for (let i = 0; i < plan.parts.length; i += 1) {
    let sound: Blob;
    try {
      sound = await next;
    } catch (err) {
      if (signal.aborted) throw err;
      onFallback((err as Error).message);
      return readOnDevice(plan, i, signal);
    }
    if (i + 1 < plan.parts.length) next = fetchPart(i + 1); // no gap between parts
    await play(sound, signal);
  }
}

/** Reads one answer aloud at a time. The server decides whose voice: private answers are read by
 *  a voice installed on this PC. */
export function useSpeaker(onProblem: (text: string) => void) {
  const [speaking, setSpeaking] = useState<number | null>(null);
  const run = useRef<AbortController | null>(null);
  const report = useRef(onProblem);
  useEffect(() => { report.current = onProblem; });

  const stop = useCallback(() => {
    run.current?.abort();
    run.current = null;
    setSpeaking(null);
  }, []);
  useEffect(() => () => run.current?.abort(), []);

  const speak = useCallback(async (id: number) => {
    run.current?.abort();
    const abort = new AbortController();
    run.current = abort;
    setSpeaking(id);
    try {
      const plan = await speechPlan(id, abort.signal);
      if (plan.engine === "device") await readOnDevice(plan, 0, abort.signal);
      else {
        await readWithSarvam(plan, abort.signal, (reason) =>
          report.current(`${reason} Reading with this PC's voice instead.`));
      }
    } catch (err) {
      if (!abort.signal.aborted) report.current(`Not read aloud: ${(err as Error).message}`);
    } finally {
      if (run.current === abort) {
        run.current = null;
        setSpeaking(null);
      }
    }
  }, []);

  return { speaking, speak, stop };
}
