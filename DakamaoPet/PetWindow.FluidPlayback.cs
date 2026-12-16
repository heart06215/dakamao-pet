// SPDX-License-Identifier: CC-BY-NC-SA-4.0
// 新增贡献的许可范围见《项目开发文档》；不替上游角色形象授予 CC 权利。
using System;
using System.Buffers;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
#if ENABLE_WEBP
using SkiaSharp;
#endif

namespace DakamaoPet;

public partial class PetWindow
{
    private sealed class FluidSequence
    {
        public string Path { get; set; } = "";
        [JsonPropertyName("frame_ms")] public int FrameMs { get; set; }
        [JsonPropertyName("duration_ms")] public int DurationMs { get; set; }
        [JsonPropertyName("frame_durations")] public int[]? FrameDurations { get; set; }
        public string Source { get; set; } = "fluid";
        public int Count { get; set; }
        [JsonIgnore] public string[]? FramePaths { get; set; }
        [JsonIgnore] public int[]? FrameStarts { get; set; }
    }
    private sealed class FluidRun
    {
        public string Key = "";
        public readonly CancellationTokenSource Cancel = new();
        public readonly ConcurrentDictionary<int,BitmapSource> Frames = new();
        public readonly Stopwatch Clock = new();
        public readonly SemaphoreSlim BufferSignal = new(0, 1);
        public volatile int RequestedIndex;
        public int BufferLimit = 24;
    }
    private sealed record FluidTimeline(Func<bool> IsPaused, Action<double>? Present, Action OnUnavailable);
    private Dictionary<string,FluidSequence> _fluidSequences = new();
    private string _fluidRoot = "";
    private string _modRoot = "";
    private Image? _fluidImage;
    private Border? _petHitSurface;
    private bool _firstFramePresented;
    private FluidRun? _fluidRun;
    private EventHandler? _fluidRendering;

    // 阶段衔接（A→B→C、循环重播、散步每步重启）：上一段自然结束时记录超出时长和结束时刻，
    // 下一段从这个时间点继续推进，并直接复用上一段已解码的首尾帧，避免每次衔接都停顿一到两帧。
    private long _fluidHandoffTimestamp;
    private double _fluidHandoffCarryMs;
    private FluidRun? _fluidHandoffRun;
    private const double FluidHandoffWindowMs = 120;
    private const double FluidHandoffMaxSkipMs = 48;

    // 已解码帧在多个循环之间复用。翻身序列内存占用大，单独走 96 帧滚动缓存，
    // 不进入这里；长序列（>100 帧）仍按需流式解码，避免常驻数百 MB。
    private readonly Dictionary<string,Dictionary<int,BitmapSource>> _fluidCache = new();
    private readonly Queue<string> _fluidCacheOrder = new();
    private readonly object _fluidCacheLock = new();
    private int _fluidCachedFrames;
    private const int FluidCacheBudget = 96;
    private const int FluidCacheSequenceLimit = 100;

    private void InitializeFluidPlayback(string modRoot)
    {
        _modRoot=modRoot;
        _fluidRoot=System.IO.Path.Combine(modRoot,"fluid");
        var manifest = AssetStore.HasVirtualLayout ? "fluid/manifest.json" : Path.Combine(_fluidRoot, "manifest.json");
        using var stream = AssetStore.OpenFrameRead(manifest);
        _fluidSequences = JsonSerializer.Deserialize<Dictionary<string, FluidSequence>>(
            stream, new JsonSerializerOptions { PropertyNameCaseInsensitive = true })
            ?? throw new InvalidDataException("动画清单无效");
        foreach (var (key, sequence) in _fluidSequences)
        {
            var separator = key.IndexOf('/');
            if (separator <= 0 || !Enum.TryParse<AnimatType>(key[(separator + 1)..], out var phase))
                throw new InvalidDataException("无效的动画阶段：" + key);
            var name = key[..separator];
            if (!_previewActions.TryGetValue(name, out var stages))
                _previewActions[name] = stages = new List<PetAnimation>();
            stages.Add(new PetAnimation(name, phase, sequence.Count, sequence.DurationMs));
        }
        foreach (var stages in _previewActions.Values)
            stages.Sort((left, right) => left.Phase.CompareTo(right.Phase));
        _fluidImage=new Image { Width=500,Height=500,Visibility=Visibility.Hidden,IsHitTestVisible=false };
        RenderOptions.SetBitmapScalingMode(_fluidImage,BitmapScalingMode.HighQuality);
        var layers=new Grid {Width=500,Height=500};
        _petHitSurface = new Border { Background = Brushes.Transparent };
        layers.Children.Add(_petHitSurface);
        layers.Children.Add(_fluidImage);
        PetView.Child=layers;
        App.WriteLog($"SMOOTH sequences={_fluidSequences.Count} cadence=timeline buffer=24 roll_buffer=96 preroll=28 cache={FluidCacheBudget} renderer=decoded_pbgra32");
    }

    private void StopFluidPlayback(bool hide=false)
    {
        if(_fluidRendering!=null) CompositionTarget.Rendering-=_fluidRendering;
        _fluidRendering=null;
        if (_fluidRun != null)
        {
            _fluidRun.Cancel.Cancel();
            try { _fluidRun.BufferSignal.Release(); } catch (SemaphoreFullException) { }
            _fluidRun = null;
        }
        _fluidHandoffTimestamp=0; _fluidHandoffCarryMs=0; _fluidHandoffRun=null;
        if(hide && _fluidImage!=null) _fluidImage.Visibility=Visibility.Hidden;
    }

    private void MarkFluidHandoff(FluidRun finished,double overshootMs)
    {
        _fluidHandoffRun=finished;
        _fluidHandoffCarryMs=Math.Max(0,overshootMs);
        _fluidHandoffTimestamp=Stopwatch.GetTimestamp();
    }

    private static double FluidHandoffOffset(long timestamp,double carry,int durationMs)
    {
        if(timestamp==0) return 0;
        var since=Stopwatch.GetElapsedTime(timestamp).TotalMilliseconds;
        if(since>FluidHandoffWindowMs) return 0;
        // 保持真实时间轴：解码等待期间已停在上一段末帧，这里补回来，而不是整体推迟。
        // 上限避免极短阶段被整段跳过。
        return Math.Clamp(carry+since,0,Math.Min(FluidHandoffMaxSkipMs,durationMs*0.5));
    }

    private void DisplayNormal() => DisplayNamedAnimation("default_breathe", AnimatType.Single);

    private void PresentFirstFrame(BitmapSource frame)
    {
        _fluidImage!.Source = frame;
        _fluidImage.Visibility = Visibility.Visible;
        if (_firstFramePresented) return;
        _firstFramePresented = true;
        App.WriteLog("PET_READY first_frame=presented");
        Dispatcher.BeginInvoke(() =>
        {
            if (IsLoaded) InitializeTray();
        }, System.Windows.Threading.DispatcherPriority.Background);
    }

    private void DisplayNamedAnimation(string name, AnimatType phase, Action? after = null)
    {
        var animation = _previewActions[name].Find(item => item.Phase == phase)
            ?? throw new InvalidDataException("缺少动画阶段：" + name + "/" + phase);
        DisplayAnimation(animation, after);
    }

    private void DisplayAnimation(PetAnimation animation, Action? after = null, FluidTimeline? timeline = null)
    {
        _showingIdlePout = false;
        var key = animation.Name + "/" + animation.Phase;
        StartFluidPlayback(animation, _fluidSequences[key], after, timeline);
    }

    private Dictionary<int,BitmapSource>? AcquireFrameCache(string key,int count,bool isRoll)
    {
        if(isRoll || count>FluidCacheSequenceLimit) return null;
        lock(_fluidCacheLock)
        {
            if(_fluidCache.TryGetValue(key,out var existing)) return existing;
            var created=new Dictionary<int,BitmapSource>();
            _fluidCache[key]=created;
            _fluidCacheOrder.Enqueue(key);
            while(_fluidCachedFrames>FluidCacheBudget && _fluidCacheOrder.Count>0)
            {
                var oldest=_fluidCacheOrder.Dequeue();
                if(oldest==key) continue; // 当前序列本次播放期间保留
                if(_fluidCache.Remove(oldest,out var removed))
                    _fluidCachedFrames-=removed.Count;
            }
            return created;
        }
    }

    private void CacheDecodedFrame(string key,Dictionary<int,BitmapSource>? cache,int index,BitmapSource bitmap)
    {
        if(cache==null) return;
        lock(_fluidCacheLock)
        {
            if(!_fluidCache.TryGetValue(key,out var current) || !ReferenceEquals(current,cache)) return;
            if(cache.ContainsKey(index)) return;
            cache[index]=bitmap;
            _fluidCachedFrames++;
        }
    }

    private (string[] Paths, int[] Starts) ResolveSequenceAssets(string key, FluidSequence sequence)
    {
        if (sequence.FramePaths != null && sequence.FrameStarts != null)
            return (sequence.FramePaths, sequence.FrameStarts);
        var root = sequence.Source == "pet" ? System.IO.Path.Combine(_modRoot, "pet", "dakamao") : _fluidRoot;
        var directory = System.IO.Path.GetFullPath(System.IO.Path.Combine(root, sequence.Path));
        if (!directory.StartsWith(System.IO.Path.GetFullPath(root) + System.IO.Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase)
            || sequence.Count < 1 || sequence.FrameMs < 1 || sequence.DurationMs < 1)
            throw new InvalidDataException("无效的流畅动画配置");
        string[] paths;
        if (AssetStore.HasVirtualLayout)
        {
            var prefix = (sequence.Source == "pet" ? "pet/dakamao/" : "fluid/") + sequence.Path.TrimEnd('/') + "/";
            paths = AssetStore.ResolveSequenceFrames(prefix, sequence.Count);
        }
        else
        {
            paths = Directory.GetFiles(directory, "frame_*.png");
            Array.Sort(paths, StringComparer.Ordinal);
        }
        if (paths.Length != sequence.Count)
            throw new InvalidDataException("动画帧数不匹配：" + key);
        var starts = new int[sequence.Count];
        if (sequence.FrameDurations != null)
        {
            if (sequence.FrameDurations.Length != sequence.Count)
                throw new InvalidDataException("动画时长不匹配：" + key);
            for (var i = 1; i < starts.Length; i++)
                starts[i] = starts[i - 1] + sequence.FrameDurations[i - 1];
        }
        else
        {
            for (var i = 0; i < starts.Length; i++)
                starts[i] = i * sequence.FrameMs;
        }
        sequence.FramePaths = paths;
        sequence.FrameStarts = starts;
        return (paths, starts);
    }

    private static BitmapSource DecodeFrame(string path)
    {
        using var stream = AssetStore.OpenFrameRead(path);
        Span<byte> header = stackalloc byte[12];
        stream.ReadExactly(header);
        stream.Position = 0;
        if (header[..4].SequenceEqual("RIFF"u8) && header[8..].SequenceEqual("WEBP"u8))
        {
#if ENABLE_WEBP
            using var input = new SKManagedStream(stream, false);
            using var codec = SKCodec.Create(input) ?? throw new InvalidDataException("WebP 解码器无法识别动画帧");
            var info = new SKImageInfo(codec.Info.Width, codec.Info.Height, SKColorType.Bgra8888, SKAlphaType.Premul);
            using var decoded = new SKBitmap(info);
            if (codec.GetPixels(info, decoded.GetPixels()) != SKCodecResult.Success)
                throw new InvalidDataException("WebP 动画帧解码失败");
            return CreateDisplayBitmap(decoded.GetPixelSpan(), info.Width, info.Height, decoded.RowBytes);
#else
            throw new InvalidDataException("此发布版本只包含 PNG 动画解码支持");
#endif
        }

        var source = BitmapDecoder.Create(stream, BitmapCreateOptions.PreservePixelFormat, BitmapCacheOption.OnLoad).Frames[0];
        var pixels = new FormatConvertedBitmap(source, PixelFormats.Pbgra32, null, 0);
        var stride = pixels.PixelWidth * 4;
        var data = ArrayPool<byte>.Shared.Rent(stride * pixels.PixelHeight);
        try
        {
            pixels.CopyPixels(data, stride, 0);
            return CreateDisplayBitmap(data.AsSpan(0, stride * pixels.PixelHeight), pixels.PixelWidth, pixels.PixelHeight, stride);
        }
        finally { ArrayPool<byte>.Shared.Return(data); }
    }

    private static BitmapSource CreateDisplayBitmap(ReadOnlySpan<byte> pixels, int width, int height, int stride)
    {
        var displayPixels = ArrayPool<byte>.Shared.Rent(pixels.Length);
        try
        {
            pixels.CopyTo(displayPixels);
            RestoreLineContrast(MemoryMarshal.Cast<byte, uint>(pixels),
                MemoryMarshal.Cast<byte, uint>(displayPixels.AsSpan(0, pixels.Length)), width, height, stride / 4);
            var bitmap = BitmapSource.Create(width, height, 96, 96, PixelFormats.Pbgra32, null, displayPixels, stride);
            bitmap.Freeze();
            return bitmap;
        }
        finally { ArrayPool<byte>.Shared.Return(displayPixels); }
    }

    private static void RestoreLineContrast(ReadOnlySpan<uint> source, Span<uint> output, int width, int height, int stride)
    {
        for (var y = 1; y < height - 1; y++)
        {
            var row = y * stride;
            for (var offset = row + 1; offset < row + width - 1; offset++)
            {
                var center = source[offset];
                var alpha = (int)(center >> 24);
                if (alpha < 112) continue;
                var left = source[offset - 1];
                var right = source[offset + 1];
                var above = source[offset - stride];
                var below = source[offset + stride];
                // A steady alpha identifies interior colors, even during sleep-pose blending.
                if (Math.Abs((int)(left >> 24) - alpha) > 6 || Math.Abs((int)(right >> 24) - alpha) > 6
                    || Math.Abs((int)(above >> 24) - alpha) > 6 || Math.Abs((int)(below >> 24) - alpha) > 6)
                    continue;

                var detail = 4 * Luma(center) - Luma(left) - Luma(right) - Luma(above) - Luma(below);
                var limit = (alpha * 8 + 127) / 255;
                var adjustment = Math.Clamp(detail / 20, -limit, limit);
                if (adjustment == 0) continue;
                var r = (uint)Math.Clamp((int)((center >> 16) & 255) + adjustment, 0, alpha);
                var g = (uint)Math.Clamp((int)((center >> 8) & 255) + adjustment, 0, alpha);
                var b = (uint)Math.Clamp((int)(center & 255) + adjustment, 0, alpha);
                output[offset] = (center & 0xff000000) | (r << 16) | (g << 8) | b;
            }
        }
    }

    private static int Luma(uint pixel) => (int)((77 * ((pixel >> 16) & 255)
        + 150 * ((pixel >> 8) & 255) + 29 * (pixel & 255)) >> 8);

    private async void StartFluidPlayback(PetAnimation animation,FluidSequence sequence,Action? after,FluidTimeline? timeline)
    {
        var image = _fluidImage!;
        // 先取出衔接信息，StopFluidPlayback 会清空它们。
        var handoffTimestamp=_fluidHandoffTimestamp;
        var handoffCarry=_fluidHandoffCarryMs;
        var handoffRun=_fluidHandoffRun;
        StopFluidPlayback();
        var run=new FluidRun { Key=animation.Name+"/"+animation.Phase };
        var isRoll=animation.Name.StartsWith("sleep_roll_",StringComparison.Ordinal);
        var cyclic=animation.IsLoop;
        run.BufferLimit=isRoll ? 96 : 24;
        var warmCount=Math.Min(sequence.Count,isRoll ? 28 : 4);
        _fluidRun=run;
        if(handoffRun!=null && handoffTimestamp!=0 && handoffRun.Key==run.Key)
        {
            // 同一序列重播：上一轮末尾已预读本轮开头几帧，直接接过来。
            foreach(var pair in handoffRun.Frames)
                if(pair.Key<warmCount || pair.Key==sequence.Count-1) run.Frames[pair.Key]=pair.Value;
        }
        try
        {
            var (paths, starts) = ResolveSequenceAssets(run.Key, sequence);
            BitmapSource Decode(int i) => DecodeFrame(paths[i]);

            var cache=AcquireFrameCache(run.Key,sequence.Count,isRoll);
            if(cache!=null)
            {
                lock(_fluidCacheLock)
                    foreach(var pair in cache) run.Frames[pair.Key]=pair.Value;
            }
            var pending=new List<int>(warmCount+1);
            for(var i=0;i<warmCount;i++)
                if(!run.Frames.ContainsKey(i)) pending.Add(i);
            if(!run.Frames.ContainsKey(sequence.Count-1)) pending.Add(sequence.Count-1);
            // 帧全部就绪时同步启动，不经过线程池往返；否则衔接处会多停一帧。
            if(pending.Count>0)
            {
                var workers = isRoll && pending.Count > 4 ? 2 : 1;
                if (workers == 1)
                {
                    await Task.Run(()=>
                    {
                        foreach(var index in pending)
                        {
                            run.Cancel.Token.ThrowIfCancellationRequested();
                            var bitmap=Decode(index);
                            run.Frames[index]=bitmap;
                            CacheDecodedFrame(run.Key,cache,index,bitmap);
                        }
                    },run.Cancel.Token);
                }
                else
                {
                    var cursor = -1;
                    await Task.WhenAll(Enumerable.Range(0, workers).Select(workerId => Task.Run(() =>
                    {
                        while (true)
                        {
                            run.Cancel.Token.ThrowIfCancellationRequested();
                            var slot = Interlocked.Increment(ref cursor);
                            if (slot >= pending.Count) break;
                            var index = pending[slot];
                            var bitmap = Decode(index);
                            run.Frames[index] = bitmap;
                            CacheDecodedFrame(run.Key, cache, index, bitmap);
                        }
                    }, run.Cancel.Token)));
                }
            }
            if(_fluidRun!=run || run.Cancel.IsCancellationRequested) return;
            PresentFirstFrame(run.Frames[0]);
            if (animation.IsTouch && animation.Phase == AnimatType.A_Start)
                PlayGhostHand();
            var offset=0d;
            if (timeline?.IsPaused() != true)
            {
                offset=FluidHandoffOffset(handoffTimestamp,handoffCarry,sequence.DurationMs);
                run.Clock.Start();
            }
            var loopInPlace = after == null && (animation.IsLoop);
            var cycleStartOffset = offset;
            var shown=0;
            var misses=0;
            var previous=-1;
            var lastRender=0d;
            var maxGap=0d;
            var ticks=0;
            var evictCursor=0;
            _fluidRendering=(_,_)=>
            {
                if(_fluidRun!=run) return;
                if (timeline?.IsPaused() == true)
                {
                    run.Clock.Stop();
                    return;
                }
                run.Clock.Start();
                var elapsed=cycleStartOffset+run.Clock.Elapsed.TotalMilliseconds;
                if(ticks>0) maxGap=Math.Max(maxGap,elapsed-lastRender);
                lastRender=elapsed; ticks++;
                if(elapsed>=sequence.DurationMs)
                {
                    if(loopInPlace)
                    {
                        // 原地无缝循环：直接对经过时间取模推进，避免每次循环重设渲染回调与时钟产生停顿。
                        App.WriteLog($"SMOOTH_END {animation.Name}/{animation.Phase} shown={shown} misses={misses} elapsed={elapsed:F0} offset={cycleStartOffset:F1} render_fps={ticks*1000/Math.Max(1,elapsed-cycleStartOffset):F1} max_gap_ms={maxGap:F1}");
                        var overshoot = elapsed - sequence.DurationMs;
                        cycleStartOffset = overshoot % sequence.DurationMs;
                        run.Clock.Restart();
                        elapsed = cycleStartOffset;
                        shown = 0; misses = 0; previous = -1; lastRender = elapsed; maxGap = 0; ticks = 1;
                    }
                    else
                    {
                        if(run.Frames.TryGetValue(sequence.Count-1,out var lastFrame)) image.Source=lastFrame;
                        StopFluidPlayback();
                        MarkFluidHandoff(run,elapsed-sequence.DurationMs);
                        App.WriteLog($"SMOOTH_END {animation.Name}/{animation.Phase} shown={shown} misses={misses} elapsed={elapsed:F0} offset={offset:F1} render_fps={ticks*1000/Math.Max(1,elapsed-offset):F1} max_gap_ms={maxGap:F1}");
                        after?.Invoke();
                        return;
                    }
                }
                var found=Array.BinarySearch(starts,(int)elapsed);
                var index=Math.Clamp(found>=0 ? found : ~found-1,0,sequence.Count-1);
                var prevReq=run.RequestedIndex;
                run.RequestedIndex=index;
                if(index!=prevReq && run.BufferSignal.CurrentCount==0)
                    try { run.BufferSignal.Release(); } catch (SemaphoreFullException) { }
                if(run.Frames.TryGetValue(index,out var bitmap))
                {
                    image.Source=bitmap;
                    if(index!=previous) { shown++; previous=index; }
                    if (timeline?.Present is { } present)
                    {
                        var last = starts.Length - 1;
                        var frame = index == last ? last
                            : index + (elapsed - starts[index]) / (starts[index + 1] - starts[index]);
                        present(last == 0 ? 1 : frame / last);
                    }
                }
                else misses++;
            };
            CompositionTarget.Rendering+=_fluidRendering;
            App.WriteLog($"SMOOTH_PLAY {animation.Name}/{animation.Phase} frames={sequence.Count} duration={sequence.DurationMs} cache={(cache!=null ? "on" : "off")}");
            if(cache==null || run.Frames.Count<sequence.Count)
            {
                var nextIndex = warmCount - 1;
                var streamWorkers = isRoll ? 2 : 1;
                var decodeTasks = Enumerable.Range(0, streamWorkers).Select(workerId => Task.Run(async () =>
                {
                    while (true)
                    {
                        run.Cancel.Token.ThrowIfCancellationRequested();
                        var requested = run.RequestedIndex;
                        while (true)
                        {
                            var curEvict = Volatile.Read(ref evictCursor);
                            if (curEvict >= requested - 2) break;
                            if (Interlocked.CompareExchange(ref evictCursor, curEvict + 1, curEvict) == curEvict)
                            {
                                if (curEvict != sequence.Count - 1) run.Frames.TryRemove(curEvict, out _);
                            }
                        }
                        if (run.Frames.Count >= run.BufferLimit)
                        {
                            await run.BufferSignal.WaitAsync(16, run.Cancel.Token);
                            continue;
                        }
                        int index;
                        while (true)
                        {
                            var current = Volatile.Read(ref nextIndex);
                            var target = Math.Max(current + 1, requested);
                            if (target >= sequence.Count - 1)
                            {
                                index = -1;
                                break;
                            }
                            if (Interlocked.CompareExchange(ref nextIndex, target, current) == current)
                            {
                                index = target;
                                break;
                            }
                        }
                        if (index < 0) break;
                        var bitmap = Decode(index);
                        run.Frames[index] = bitmap;
                        CacheDecodedFrame(run.Key, cache, index, bitmap);
                    }
                    // 循环序列：提前解码下一轮开头几帧，重播时无需等待。
                    if (cyclic)
                        for (var i = 0; i < warmCount; i++)
                        {
                            run.Cancel.Token.ThrowIfCancellationRequested();
                            if (run.Frames.ContainsKey(i)) continue;
                            var bitmap = Decode(i);
                            run.Frames[i] = bitmap;
                            CacheDecodedFrame(run.Key, cache, i, bitmap);
                        }
                }, run.Cancel.Token));
                await Task.WhenAll(decodeTasks);
            }
        }
        catch(OperationCanceledException) { }
        catch(Exception ex)
        {
            if(_fluidRun==run)
            {
                App.WriteLog("SMOOTH fallback "+ex.Message);
                StopFluidPlayback();
                if (timeline != null) timeline.OnUnavailable();
                else after?.Invoke();
            }
        }
    }
}
