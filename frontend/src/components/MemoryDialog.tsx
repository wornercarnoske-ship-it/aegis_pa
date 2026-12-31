import { useEffect, useId, useRef, useState } from "react";
import { Archive, NotebookPen, Presentation, Settings2, UserRound, X } from "lucide-react";
import { useDialogLightDismiss } from "../hooks/useDialogLightDismiss";
import type { SessionItem } from "../types";
import { About } from "./memory/About";
import { Notes } from "./memory/Notes";
import { Meetings, type Selected } from "./memory/Meetings";
import { MemorySettings, PreviousFiles } from "./memory/Settings";
import "./memory/memory.css";

interface MemoryDialogProps {
  open: boolean;
  onClose: () => void;
  sessions: SessionItem[];
  activeSessionId: string | null;
}

const tabs = [
  ["关于我", UserRound],
  ["我的记事", NotebookPen],
  ["会议回顾", Presentation],
  ["整理设置", Settings2],
  ["旧资料", Archive],
] as const;

export function MemoryDialog({ open, onClose, sessions, activeSessionId }: MemoryDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const [tab, setTab] = useState<(typeof tabs)[number][0]>("关于我");
  const [linkedMeeting, setLinkedMeeting] = useState<Selected | null>(null);

  useDialogLightDismiss(dialogRef, open);
  useEffect(() => {
    const dialog = dialogRef.current;
    if (open) {
      if (dialog && !dialog.open) dialog.showModal();
    } else {
      if (dialog?.open) dialog.close();
      setLinkedMeeting(null);
    }
  }, [open]);

  return (
    <dialog
      className="pa-memory"
      ref={dialogRef}
      {...({ closedby: "any" } as Record<string, string>)}
      aria-labelledby={titleId}
      onClose={e => { if (e.currentTarget === e.target) onClose(); }}
    >
      <header>
        <div className="m-row justify-between">
          <h1 id={titleId} className="text-base font-semibold">个人记忆</h1>
          <button type="button" onClick={onClose} aria-label="关闭窗口"
            className="pa-icon-btn rounded-lg text-[var(--text-muted)] hover:bg-[var(--bg-subtle)]">
            <X size={17} aria-hidden />
          </button>
        </div>
        <nav aria-label="个人记忆分类">
          {tabs.map(([label, Icon]) => (
            <button key={label} type="button" aria-pressed={label === tab}
              onClick={() => { setLinkedMeeting(null); setTab(label); }}>
              <Icon size={15} aria-hidden />{label}
            </button>
          ))}
        </nav>
      </header>
      {open && (
        <div key={tab} className="pa-scroll m-body">
          {tab === "关于我" && <About sessions={sessions} />}
          {tab === "我的记事" && <Notes onMeeting={meeting => { setLinkedMeeting(meeting); setTab("会议回顾"); }} />}
          {tab === "会议回顾" && <Meetings linked={linkedMeeting} onBack={() => { setLinkedMeeting(null); setTab("我的记事"); }} />}
          {tab === "整理设置" && <MemorySettings sessions={sessions} activeSessionId={activeSessionId} />}
          {tab === "旧资料" && <PreviousFiles />}
        </div>
      )}
    </dialog>
  );
}
