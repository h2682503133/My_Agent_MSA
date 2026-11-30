using System;
using System.Collections.Generic;
using System.Linq;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace MyAgentAdminPanel.Services;

/// <summary>有序回复条目：一条消息，或一组动作。</summary>
public sealed record ReplyItem(string Kind, string Text, IReadOnlyList<VrcAction> Actions);

public sealed partial class VrchatOscService
{
    /// <summary>条目之间的间隔（秒）。</summary>
    public double SequenceGapSeconds { get; set; } = 3.0;

    /// <summary>按 ⟦vrc:…⟧ 块拆成有序条目（走解析服务的 /sequence）。</summary>
    public async Task<(List<ReplyItem> Items, string Error)> ParseSequenceAsync(
        string replyText, string avatarId = "", CancellationToken ct = default)
    {
        var body = JsonSerializer.Serialize(new { text = replyText, avatar_id = avatarId });
        using var content = new StringContent(body, Encoding.UTF8, "application/json");
        using var resp = await _http.PostAsync(_parseBase + "/sequence", content, ct).ConfigureAwait(false);
        var json = await resp.Content.ReadAsStringAsync(ct).ConfigureAwait(false);
        using var doc = JsonDocument.Parse(json);
        var root = doc.RootElement;
        var error = root.TryGetProperty("error", out var eEl) ? eEl.GetString() ?? "" : "";
        var items = new List<ReplyItem>();
        if (root.TryGetProperty("items", out var arr) && arr.ValueKind == JsonValueKind.Array)
        {
            foreach (var it in arr.EnumerateArray())
            {
                var kind = it.TryGetProperty("kind", out var kEl) ? kEl.GetString() ?? "" : "";
                if (kind == "message")
                {
                    var text = it.TryGetProperty("text", out var tEl) ? tEl.GetString() ?? "" : "";
                    if (text.Length > 0) items.Add(new ReplyItem("message", text, Array.Empty<VrcAction>()));
                    continue;
                }
                var acts = new List<VrcAction>();
                if (it.TryGetProperty("actions", out var aArr) && aArr.ValueKind == JsonValueKind.Array)
                {
                    foreach (var a in aArr.EnumerateArray())
                    {
                        var name = a.TryGetProperty("name", out var nEl) ? nEl.GetString() ?? "" : "";
                        var args = a.TryGetProperty("args", out var argEl) ? argEl.Clone() : default;
                        if (name.Length > 0) acts.Add(new VrcAction(name, args));
                    }
                }
                if (acts.Count > 0) items.Add(new ReplyItem("actions", "", acts));
            }
        }
        return (items, error);
    }

    /// <summary>按顺序播放：消息 → 说话；动作 → 执行；条目之间间隔 SequenceGapSeconds。</summary>
    public async Task<string> ReplySequencedAsync(string replyText, string avatarId = "",
                                                  CancellationToken ct = default)
    {
        var (items, error) = await ParseSequenceAsync(replyText, avatarId, ct).ConfigureAwait(false);
        if (error.Length > 0) return error;
        for (var i = 0; i < items.Count; i++)
        {
            ct.ThrowIfCancellationRequested();
            var item = items[i];
            if (item.Kind == "message") await SayAsync(item.Text).ConfigureAwait(false);
            else foreach (var action in item.Actions) Execute(action);

            if (i < items.Count - 1 && SequenceGapSeconds > 0)
                await Task.Delay(TimeSpan.FromSeconds(SequenceGapSeconds), ct).ConfigureAwait(false);
        }
        return "";
    }
}