import { useState } from "react";
import { getChannels, getComments } from "../lib/api";
import { useLoad } from "../lib/hooks";
import { ago, istDateTime, num } from "../lib/format";
import { Badge, ChannelLink, Empty, ErrorBox, Loading, PageHead } from "../components/ui";

// Comment text comes from strangers: it is rendered as plain text only.
function Comment({ c }) {
  return (
    <div className="min-w-0">
      <div className="muted flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
        <b className="text-[var(--text)]">{c.author || "Unknown"}</b>
        {c.by_owner ? <Badge tone="info">You</Badge> : null}
        <span title={istDateTime(c.published_at)}>{ago(c.published_at)}</span>
        {c.likes ? <span>{num(c.likes)} like{c.likes === 1 ? "" : "s"}</span> : null}
      </div>
      <p className="mt-1 whitespace-pre-wrap break-words text-sm">{c.text}</p>
    </div>
  );
}

export default function CommentsPage() {
  const [channel, setChannel] = useState("");
  const { data: channels } = useLoad(getChannels);
  const { data, error, reload } = useLoad(() => getComments({ channel_key: channel || undefined }), [channel], 60000);

  return (
    <div>
      <PageHead title="Comments" sub="Public comments on all channels, newest activity first. Fetched with the YouTube stats, about every 3 hours.">
        <select className="input" value={channel} onChange={(e) => setChannel(e.target.value)}>
          <option value="">All channels</option>
          {(channels || []).map((c) => <option key={c.key} value={c.key}>{c.name}</option>)}
        </select>
      </PageHead>
      {error && !data ? <ErrorBox error={error} onRetry={reload} /> : !data ? <Loading what="comments" /> : data.threads.length === 0 ? (
        <Empty>No comments yet. Comments held for review on YouTube do not show here.</Empty>
      ) : (
        <div className="space-y-3">
          <div className="muted text-xs">{data.total} comment{data.total === 1 ? "" : "s"}, including replies</div>
          {data.threads.map((t) => (
            <div key={t.id} className="card p-4">
              <div className="muted mb-3 flex flex-wrap items-center gap-2 text-xs">
                {t.channel_key ? <ChannelLink k={t.channel_key} name={t.channel_name} size={18} /> : null}
                <span>on</span>
                <span className="min-w-0 truncate">{t.video_title || "a video or the channel page"}</span>
              </div>
              <Comment c={t} />
              {t.replies.length ? (
                <div className="hairline mt-3 space-y-3 border-l pl-3">
                  {t.replies.map((r) => <Comment key={r.id} c={r} />)}
                </div>
              ) : null}
              {t.url ? <a className="btn mt-3 !px-2 !py-1 !text-xs" href={t.url} target="_blank" rel="noreferrer">Open on YouTube ↗</a> : null}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
