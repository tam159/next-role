import { AlertCircle, CheckCircle2, StopCircle, type LucideIcon } from "lucide-react";
import { cn } from "@/lib/utils";

const NOTICES: Record<string, { text: string; icon: LucideIcon; iconClassName: string }> = {
  success: { text: "finished", icon: CheckCircle2, iconClassName: "text-success" },
  error: { text: "didn't finish", icon: AlertCircle, iconClassName: "text-destructive" },
  timeout: { text: "ran out of time", icon: AlertCircle, iconClassName: "text-destructive" },
  cancelled: { text: "was stopped", icon: StopCircle, iconClassName: "text-tertiary" },
};

/**
 * Marks where the main agent learned how a background subagent ended. The
 * server delivers that as a user message, which the user never wrote.
 */
export function BackgroundNotice({ name, status }: { name: string; status: string }) {
  const notice = NOTICES[status] ?? {
    text: "has an update",
    icon: CheckCircle2,
    iconClassName: "text-tertiary",
  };
  const Icon = notice.icon;
  return (
    <p className="mt-6 flex items-center gap-2 pl-10 text-xs text-tertiary">
      <Icon size={13} className={cn("shrink-0", notice.iconClassName)} aria-hidden />
      {name} {notice.text}
    </p>
  );
}
