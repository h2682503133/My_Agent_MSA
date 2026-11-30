using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.RegularExpressions;

namespace MyAgentAdminPanel.Services;

/// <summary>判断一句话是否在“让 AI 看画面”（需要附截图）。</summary>
/// <remarks>
/// 策略偏“宁可多截一张”：没有黑名单，只排除明确的否定（看不见/别看…）。
/// 多截一张的代价远小于“该看没看”。
/// </remarks>
public static class VisionIntent
{
    // 明确的“看”/“截图”/“描述一下我”意图（宽松匹配，命中即要截图）
    private static readonly string[] StrongPatterns =
    {
        // 看
        "你看", "看看", "看一下", "看下", "瞧", "瞅", "瞄", "瞥", "瞟", "望一眼", "望过去",
        "看到", "看图", "画面", "这边", "那边", "这里", "那里", "面前", "脚下", "身边",
        // 截图/拍照
        "截图", "截个图", "拍一张", "拍张", "拍个照", "发张图", "发图", "照相", "照片",
        // 描述我（隐含要求看画面）
        "什么样", "穿什么", "穿的什么", "什么打扮", "打扮", "在做什么", "做什么", "干嘛", "干什么",
        // 英文
        "look", "see this", "check this", "what do you see", "can you see", "do you see",
        "what am i", "describe", "screenshot", "photo",
    };

    // 单独的“看/瞧/瞅/瞄/瞥”也认（否定见 Negation）
    private static readonly Regex BareLook = new(@"(?<![不觉睡])(?:看|瞧|瞅|瞄|瞥|瞟)(?![不见过好])", RegexOptions.Compiled);
    private static readonly Regex Negation = new(@"(别看|不要看|不用看|没看|看不见|看不到)", RegexOptions.Compiled);

    /// <summary>是否要附带截图。</summary>
    public static bool WantsScreenshot(string? text)
    {
        var t = (text ?? "").Trim();
        if (t.Length == 0) return false;
        if (Negation.IsMatch(t)) return false;
        var lower = t.ToLowerInvariant();
        if (StrongPatterns.Any(p => lower.Contains(p, StringComparison.Ordinal))) return true;
        return BareLook.IsMatch(t);
    }

    /// <summary>命中的关键词（便于日志/解释）。</summary>
    public static IReadOnlyList<string> Matches(string? text)
    {
        var t = (text ?? "").Trim();
        if (t.Length == 0) return Array.Empty<string>();
        if (Negation.IsMatch(t)) return Array.Empty<string>();
        var lower = t.ToLowerInvariant();
        var hits = StrongPatterns.Where(p => lower.Contains(p, StringComparison.Ordinal)).ToList();
        var m = BareLook.Match(t);
        if (m.Success) hits.Add(m.Value);
        return hits;
    }
}
