import { Suspense } from "react";
import { ChatView, ChatFrame } from "./ChatView";
import "./chat.css";

/** The open conversation is in the URL (?c=12), so a reload or the back button keeps it. */
export default function ChatPage() {
  return <Suspense fallback={<ChatFrame />}><ChatView /></Suspense>;
}
