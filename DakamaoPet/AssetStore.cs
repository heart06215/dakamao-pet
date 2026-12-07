// SPDX-License-Identifier: CC-BY-NC-SA-4.0
// 新增贡献的许可范围见《项目开发文档》与 THIRD-PARTY-NOTICES.md。
using System;
using System.Buffers.Binary;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text.Json;
using Microsoft.Win32.SafeHandles;

namespace DakamaoPet;

/// <summary>Reads published archives, legacy virtual layouts and development frames.</summary>
internal static class AssetStore
{
    private readonly record struct PakEntry(long Offset, int Length);

    private sealed class PakSliceStream : Stream
    {
        private readonly SafeFileHandle _handle;
        private readonly long _baseOffset;
        private readonly int _length;
        private long _position;

        public PakSliceStream(SafeFileHandle handle, long baseOffset, int length)
        {
            _handle = handle;
            _baseOffset = baseOffset;
            _length = length;
        }

        public override bool CanRead => true;
        public override bool CanSeek => true;
        public override bool CanWrite => false;
        public override long Length => _length;
        public override long Position
        {
            get => _position;
            set => Seek(value, SeekOrigin.Begin);
        }

        public override int Read(byte[] buffer, int offset, int count) => Read(buffer.AsSpan(offset, count));

        public override int Read(Span<byte> buffer)
        {
            if (buffer.IsEmpty || _position >= _length) return 0;
            var toRead = (int)Math.Min(buffer.Length, _length - _position);
            var read = RandomAccess.Read(_handle, buffer[..toRead], _baseOffset + _position);
            _position += read;
            return read;
        }

        public override long Seek(long offset, SeekOrigin origin)
        {
            var next = origin switch
            {
                SeekOrigin.Begin => offset,
                SeekOrigin.Current => _position + offset,
                SeekOrigin.End => _length + offset,
                _ => throw new ArgumentOutOfRangeException(nameof(origin))
            };
            if (next < 0) throw new IOException("Seek before beginning of entry");
            _position = next;
            return _position;
        }

        public override void Flush() { }
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    }

    private static Dictionary<string, string>? _virtualBlobPaths;
    private static Dictionary<string, PakEntry>? _pakEntries;
    private static SafeFileHandle? _pakHandle;
    public static bool HasVirtualLayout => _pakEntries != null || _virtualBlobPaths != null;

    public static string Prepare(string baseDirectory)
    {
        var bundled = Path.GetFullPath(Path.Combine(baseDirectory, "PetMod"));
        if (Environment.ProcessPath is { } executable && OpenPak(executable, embedded: true))
            return bundled;

        var pakPath = Path.Combine(baseDirectory, "PetMod.pak");
        if (File.Exists(pakPath))
        {
            OpenPak(pakPath, embedded: false);
            return bundled;
        }

        var layoutPath = Path.Combine(bundled, "layout.json");
        if (File.Exists(layoutPath))
        {
            var layout = JsonSerializer.Deserialize<Dictionary<string, string>>(File.ReadAllText(layoutPath))
                ?? throw new InvalidDataException("layout.json 格式无效");
            var map = new Dictionary<string, string>(layout.Count, StringComparer.OrdinalIgnoreCase);
            foreach (var (logical, blob) in layout)
            {
                var source = Path.GetFullPath(Path.Combine(bundled, blob));
                if (!source.StartsWith(bundled + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                    throw new InvalidDataException("layout.json 路径越界");
                map.Add(logical, source);
            }
            _virtualBlobPaths = map;
        }
        return bundled;
    }

    private static bool OpenPak(string path, bool embedded)
    {
        var clock = Stopwatch.StartNew();
        var handle = File.OpenHandle(path, FileMode.Open, FileAccess.Read, FileShare.Read, FileOptions.RandomAccess);
        var retained = false;
        try
        {
            var packSize = RandomAccess.GetLength(handle);
            var packOffset = 0L;
            if (embedded)
            {
                // 发布脚本在 EXE 末尾依次追加素材包、DKMPEND1 标记和 64 位包长度。
                Span<byte> footer = stackalloc byte[16];
                if (packSize < footer.Length) return false;
                var footerOffset = packSize - footer.Length;
                ReadExactly(handle, footer, footerOffset);
                if (!footer[..8].SequenceEqual("DKMPEND1"u8)) return false;

                packSize = BinaryPrimitives.ReadInt64LittleEndian(footer[8..]);
                if (packSize < 16 || packSize > footerOffset)
                    throw new InvalidDataException("便携版 PetMod.pak 长度无效");
                packOffset = footerOffset - packSize;
            }

            Span<byte> header = stackalloc byte[16];
            ReadExactly(handle, header, packOffset);
            if (!header[..8].SequenceEqual("DKMPAK01"u8))
                throw new InvalidDataException("PetMod.pak 文件头无效");
            var indexLength = BinaryPrimitives.ReadInt32LittleEndian(header[8..]);
            if (indexLength <= 0 || indexLength > 16 * 1024 * 1024 || indexLength > packSize - 16)
                throw new InvalidDataException("PetMod.pak 索引大小无效");
            using var index = new PakSliceStream(handle, packOffset + 16, indexLength);
            using var doc = JsonDocument.Parse(index);
            var entries = new Dictionary<string, PakEntry>(StringComparer.OrdinalIgnoreCase);
            var dataBase = 16L + indexLength;
            foreach (var property in doc.RootElement.EnumerateObject())
            {
                var offset = property.Value[0].GetInt64();
                var length = property.Value[1].GetInt32();
                if (length <= 0 || offset < 0 || offset > packSize - dataBase - length)
                    throw new InvalidDataException("PetMod.pak 条目越界：" + property.Name);
                entries.Add(property.Name, new PakEntry(packOffset + dataBase + offset, length));
            }
            _pakHandle = handle;
            _pakEntries = entries;
            retained = true;
            App.WriteLog($"ASSET_STORE pak_index entries={entries.Count} embedded={embedded} elapsed_ms={clock.ElapsedMilliseconds}");
            return true;
        }
        finally
        {
            if (!retained) handle.Dispose();
        }
    }

    private static void ReadExactly(SafeFileHandle handle, Span<byte> data, long offset)
    {
        while (!data.IsEmpty)
        {
            var read = RandomAccess.Read(handle, data, offset);
            if (read == 0) throw new EndOfStreamException();
            offset += read;
            data = data[read..];
        }
    }

    public static string[] ResolveSequenceFrames(string logicalPrefix, int expectedCount)
    {
        IEnumerable<string>? keys = _pakEntries?.Keys ?? (IEnumerable<string>?)_virtualBlobPaths?.Keys;
        if (keys == null)
            return Array.Empty<string>();
        var list = new List<string>(expectedCount);
        foreach (var key in keys)
        {
            if (key.StartsWith(logicalPrefix, StringComparison.OrdinalIgnoreCase)
                && (key.EndsWith(".png", StringComparison.OrdinalIgnoreCase)
                    || key.EndsWith(".webp", StringComparison.OrdinalIgnoreCase)))
            {
                var fileName = key.AsSpan(logicalPrefix.Length);
                if (fileName.IndexOf('/') < 0 && fileName.StartsWith("frame_", StringComparison.OrdinalIgnoreCase))
                    list.Add(key);
            }
        }
        list.Sort(StringComparer.Ordinal);
        return list.ToArray();
    }

    public static Stream OpenFrameRead(string logicalOrPhysicalPath)
    {
        if (_pakEntries != null && _pakHandle != null && _pakEntries.TryGetValue(logicalOrPhysicalPath, out var entry))
            return new PakSliceStream(_pakHandle, entry.Offset, entry.Length);
        if (_virtualBlobPaths != null && _virtualBlobPaths.TryGetValue(logicalOrPhysicalPath, out var physical))
            return File.OpenRead(physical);
        return File.OpenRead(logicalOrPhysicalPath);
    }

}
