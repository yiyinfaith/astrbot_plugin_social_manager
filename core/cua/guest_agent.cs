// guest_agent.py 的 Windows 版：Windows 沙盒里没有 python3，由系统自带的 csc.exe 编译后执行。
// 用法和参数、结果的格式都相同：agent.exe <动作> <参数文件>。只能用 C# 5 的语法。

using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;

// 没有这一行时按旧版本的规则处理路径，不能用 \\?\ 开头的长路径
[assembly: System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.8")]

static class Agent
{
    const string Mark = "@@SOCIAL@@";
    // 和 Python 版相同：创建时间的余量
    const long Margin = 120L * 1000000000L;
    const long Epoch = 116444736000000000L;
    static readonly string[] Browsers =
        { "chrome", "chromium", "msedge", "firefox", "brave" };

    // ---------- 系统接口 ----------

    [StructLayout(LayoutKind.Sequential)]
    struct BasicInfo
    {
        public long Creation, Access, Write, Change;
        public uint Attributes;
    }

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern IntPtr CreateFileW(string name, uint access, uint share,
        IntPtr security, uint creation, uint flags, IntPtr template);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetFileInformationByHandleEx(IntPtr file, int kind,
        out BasicInfo info, uint size);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CloseHandle(IntPtr handle);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool MoveFileExW(string from, string to, uint flags);

    static long Nano(long filetime)
    {
        return Math.Max(0, (filetime - Epoch) * 100);
    }

    static DateTime Stamp(long nano)
    {
        return DateTime.FromFileTimeUtc(nano / 100 + Epoch);
    }

    // 状态时间：改名、改属性、改内容都会变
    static long Changed(string full)
    {
        // FILE_READ_ATTRIBUTES，别的程序占用着也能打开；目录要 BACKUP_SEMANTICS
        IntPtr handle = CreateFileW(full, 0x80, 7, IntPtr.Zero, 3, 0x02200000, IntPtr.Zero);
        if (handle == new IntPtr(-1))
            throw new IOException("无法读取");
        try
        {
            BasicInfo info;
            if (!GetFileInformationByHandleEx(handle, 0, out info,
                    (uint)Marshal.SizeOf(typeof(BasicInfo))))
                throw new IOException("无法读取");
            return Nano(info.Change);
        }
        finally { CloseHandle(handle); }
    }

    // ---------- JSON ----------

    static string Quote(string text)
    {
        var made = new StringBuilder("\"");
        foreach (char x in text)
        {
            if (x == '"' || x == '\\') made.Append('\\').Append(x);
            else if (x < ' ' || x > '~') made.Append("\\u").Append(((int)x).ToString("x4"));
            else made.Append(x);
        }
        return made.Append('"').ToString();
    }

    static string Text(long value) { return value.ToString(CultureInfo.InvariantCulture); }

    static object Parse(string text)
    {
        var parser = new JavaScriptSerializer();
        parser.MaxJsonLength = int.MaxValue;
        parser.RecursionLimit = 100;
        return parser.DeserializeObject(text);
    }

    static string Unzip(string path)
    {
        using (var file = File.OpenRead(path))
        using (var zip = new GZipStream(file, CompressionMode.Decompress))
        using (var reader = new StreamReader(zip, new UTF8Encoding(false)))
            return reader.ReadToEnd();
    }

    static StreamWriter Zip(string path)
    {
        var zip = new GZipStream(File.Create(path), CompressionLevel.Fastest);
        return new StreamWriter(zip, new ASCIIEncoding(), 1 << 16);
    }

    static object[] List(object value) { return (object[])value; }
    static long Whole(object value) { return Convert.ToInt64(value); }

    // ---------- 路径 ----------

    static string root;

    static void Open(Dictionary<string, object> args)
    {
        root = (string)args["root"];
        if (string.IsNullOrEmpty(root))
            root = Environment.GetEnvironmentVariable("USERPROFILE");
        root = @"\\?\" + Path.GetFullPath(root).TrimEnd('\\');
    }

    static string Full(string path)
    {
        return path == "" ? root : root + "\\" + path.Replace('/', '\\');
    }

    static bool Linked(FileSystemInfo item)
    {
        return (item.Attributes & FileAttributes.ReparsePoint) != 0;
    }

    static void Clear(string full)
    {
        if (Directory.Exists(full))
        {
            var info = new DirectoryInfo(full);
            if (!Linked(info))
                foreach (var item in info.GetFileSystemInfos())
                    Clear(@"\\?\" + item.FullName.Replace(@"\\?\", ""));
            info.Attributes = FileAttributes.Directory;
            Directory.Delete(full);
        }
        else if (File.Exists(full))
        {
            File.SetAttributes(full, FileAttributes.Normal);
            File.Delete(full);
        }
    }

    // 确保上级目录都是真的目录
    static void Above(string path)
    {
        int at = -1;
        while ((at = path.IndexOf('/', at + 1)) > 0)
            Folder(Full(path.Substring(0, at)));
    }

    static void Folder(string full)
    {
        if (Directory.Exists(full) && !Linked(new DirectoryInfo(full))) return;
        Clear(full);
        Directory.CreateDirectory(full);
    }

    // ---------- 不保存的内容 ----------

    static readonly List<Regex> names = new List<Regex>();
    static readonly List<Regex[]> paths = new List<Regex[]>();
    // 目录 -> 里面只保存哪些
    static readonly List<KeyValuePair<string, string[]>> only =
        new List<KeyValuePair<string, string[]>>();

    static Regex Glob(string rule)
    {
        var made = new StringBuilder("^");
        for (int i = 0; i < rule.Length; i++)
        {
            int end;
            if (rule[i] == '*') made.Append(".*");
            else if (rule[i] == '?') made.Append('.');
            else if (rule[i] == '[' && (end = rule.IndexOf(']', i + 2)) > 0)
            {
                string set = rule.Substring(i + 1, end - i - 1).Replace("\\", "\\\\");
                made.Append('[').Append(set[0] == '!' ? "^" + set.Substring(1) : set);
                made.Append(']');
                i = end;
            }
            else made.Append(Regex.Escape(rule[i].ToString()));
        }
        // Windows 的文件名不分大小写
        return new Regex(made.Append('$').ToString(), RegexOptions.IgnoreCase
            | RegexOptions.Singleline | RegexOptions.CultureInvariant);
    }

    static void LoadRules(Dictionary<string, object> args)
    {
        foreach (string rule in List(args["exclude"]))
        {
            if (!rule.StartsWith("/")) { names.Add(Glob(rule)); continue; }
            var parts = new List<Regex>();
            foreach (string part in rule.Trim('/').Split('/')) parts.Add(Glob(part));
            paths.Add(parts.ToArray());
        }
        object found;
        if (!args.TryGetValue("only", out found) || found == null) return;
        foreach (var pair in (Dictionary<string, object>)found)
        {
            var kept = new List<string>();
            foreach (string x in List(pair.Value)) kept.Add(pair.Key + "/" + x);
            only.Add(new KeyValuePair<string, string[]>(pair.Key, kept.ToArray()));
        }
    }

    static bool Under(string path, string folder)
    {
        return path.StartsWith(folder + "/", StringComparison.OrdinalIgnoreCase);
    }

    static bool Skipped(string path)
    {
        string[] parts = path.Split('/');
        foreach (var rule in names)
            if (rule.IsMatch(parts[parts.Length - 1])) return true;
        foreach (var rule in paths)
        {
            if (rule.Length != parts.Length) continue;
            bool same = true;
            for (int i = 0; same && i < parts.Length; i++) same = rule[i].IsMatch(parts[i]);
            if (same) return true;
        }
        foreach (var rule in only)
        {
            if (!Under(path, rule.Key)) continue;
            bool kept = false;
            foreach (string x in rule.Value)
                kept |= Under(path, x) || Under(x, path)
                    || string.Equals(path, x, StringComparison.OrdinalIgnoreCase);
            if (!kept) return true;
        }
        return false;
    }

    // ---------- 动作 ----------

    static long count, limit, start;
    static readonly List<string> errors = new List<string>();

    static string Scan(Dictionary<string, object> args)
    {
        Open(args);
        LoadRules(args);
        limit = Whole(args["limit"]);
        object age;
        // 不知道什么时候创建的，全部算用户的
        if (!(bool)args["everything"] && args.TryGetValue("age", out age) && age != null)
        {
            long now = Nano(DateTime.UtcNow.ToFileTimeUtc());
            start = now - Whole(age) * 1000000000L - Margin;
        }
        using (var output = Zip((string)args["out"])) Walk(output, "");
        return "{\"root\":" + Quote(root.Substring(4).Replace('\\', '/')) + ",\"count\":"
            + Text(count) + ",\"errors\":[" + string.Join(",", errors) + "]}";
    }

    static void Walk(StreamWriter output, string folder)
    {
        FileSystemInfo[] items;
        try { items = new DirectoryInfo(Full(folder)).GetFileSystemInfos(); }
        catch (Exception exc)
        {
            if (errors.Count < 2000)
                errors.Add("[" + Quote(folder) + "," + Quote(exc.GetType().Name) + "]");
            return;
        }
        foreach (var item in items)
        {
            string path = folder == "" ? item.Name : folder + "/" + item.Name;
            // 链接要管理员权限才能新建，恢复不了；系统自带的「My Documents」等也是链接
            if (Linked(item) || Skipped(path)) continue;
            bool inner = item is DirectoryInfo;
            long changed, written, size;
            try
            {
                changed = Changed(Full(path));
                written = Nano(item.LastWriteTimeUtc.ToFileTimeUtc());
                size = inner ? 0 : ((FileInfo)item).Length;
            }
            catch (Exception) { continue; }
            if (changed >= start)
            {
                if (count++ >= limit) throw new InvalidDataException("文件太多");
                output.Write("[" + Quote(path) + (inner ? ",\"d\",493," : ",\"f\",420,")
                    + Text(written) + "," + Text(changed) + "," + Text(size) + ",\"\"]\n");
            }
            if (inner) Walk(output, path);
        }
    }

    static string Pack(Dictionary<string, object> args)
    {
        Open(args);
        int chunk = (int)Whole(args["chunk"]);
        var known = new HashSet<string>(Unzip((string)args["known"])
            .Split(new[] { '\n', '\r', ' ' }, StringSplitOptions.RemoveEmptyEntries));
        var files = new List<string>();
        var blobs = new List<string>();
        long offset = 0;
        var buffer = new byte[chunk];
        using (var hash = SHA256.Create())
        using (var output = File.Create((string)args["out"]))
        {
            foreach (object entry in List(args["items"]))
            {
                object[] item = List(entry);
                string path = (string)item[0];
                long first = Whole(item[1]), many = Whole(item[2]);
                string head = "{\"path\":" + Quote(path) + ",\"first\":" + Text(first);
                var chunks = new List<string>();
                try
                {
                    string full = Full(path);
                    using (var file = new FileStream(full, FileMode.Open, FileAccess.Read,
                               FileShare.ReadWrite | FileShare.Delete, 1 << 16))
                    {
                        string stat = Text(file.Length) + ","
                            + Text(Nano(File.GetLastWriteTimeUtc(full).ToFileTimeUtc()))
                            + "," + Text(Changed(full));
                        file.Seek(first * chunk, SeekOrigin.Begin);
                        for (long i = 0; i < many; i++)
                        {
                            int size = 0, got;
                            while (size < chunk
                                && (got = file.Read(buffer, size, chunk - size)) > 0)
                                size += got;
                            if (size == 0) break;
                            string digest = BitConverter.ToString(
                                hash.ComputeHash(buffer, 0, size)).Replace("-", "").ToLower();
                            chunks.Add("[\"" + digest + "\", " + Text(size) + "]");
                            if (!known.Add(digest)) continue;
                            output.Write(buffer, 0, size);
                            blobs.Add("[\"" + digest + "\"," + Text(offset) + ","
                                + Text(size) + "]");
                            offset += size;
                        }
                        files.Add(head + ",\"chunks\":[" + string.Join(", ", chunks)
                            + "],\"stat\":[" + stat + "]}");
                    }
                }
                catch (Exception exc)
                {
                    if (!(exc is IOException || exc is UnauthorizedAccessException)) throw;
                    files.Add(head + ",\"chunks\":[],\"error\":" + Quote("无法读取") + "}");
                }
            }
        }
        using (var output = Zip((string)args["index"]))
            output.Write("{\"files\": [" + string.Join(", ", files) + "], \"blobs\": ["
                + string.Join(", ", blobs) + "]}");
        return "{\"size\":" + Text(offset) + "}";
    }

    // 还没写完的内容先放在这里
    static string PartOf(string full)
    {
        int at = full.LastIndexOf('\\');
        using (var hash = SHA256.Create())
        {
            byte[] made = hash.ComputeHash(Encoding.UTF8.GetBytes(full.Substring(at + 1)));
            string name = BitConverter.ToString(made, 0, 8).Replace("-", "").ToLower();
            return full.Substring(0, at) + "\\.social-part-" + name;
        }
    }

    static string Unpack(Dictionary<string, object> args)
    {
        Open(args);
        string source = args["data"] as string;
        var buffer = new byte[1 << 20];
        using (var data = string.IsNullOrEmpty(source) ? null : File.OpenRead(source))
            foreach (object entry in List(Parse(Unzip((string)args["index"]))))
            {
                object[] item = List(entry);
                string path = (string)item[0], full = Full(path);
                Above(path);
                if ((string)item[1] == "d") { Folder(full); continue; }
                if ((string)item[1] != "f") continue;
                object[] parts = List(item[6]);
                string part = PartOf(full);
                if (parts.Length == 0 || Whole(List(parts[0])[0]) == 0) Clear(part);
                using (var output = new FileStream(part, FileMode.OpenOrCreate, FileAccess.Write))
                {
                    foreach (object x in parts)
                    {
                        object[] piece = List(x);
                        output.Seek(Whole(piece[0]), SeekOrigin.Begin);
                        data.Seek(Whole(piece[1]), SeekOrigin.Begin);
                        long left = Whole(piece[2]);
                        while (left > 0)
                        {
                            int got = data.Read(buffer, 0, (int)Math.Min(left, buffer.Length));
                            if (got == 0) throw new EndOfStreamException("内容不完整");
                            output.Write(buffer, 0, got);
                            left -= got;
                        }
                    }
                    if ((bool)item[7]) output.SetLength(Whole(item[5]));
                }
                if (!(bool)item[7]) continue;
                File.SetLastWriteTimeUtc(part, Stamp(Whole(item[3])));
                if (Directory.Exists(full)) Clear(full);
                else if (File.Exists(full)) File.SetAttributes(full, FileAttributes.Normal);
                if (!MoveFileExW(part, full, 1))
                    throw new IOException("写不进 " + path + "（" + Marshal.GetLastWin32Error() + "）");
            }
        return "{}";
    }

    static string Seal(Dictionary<string, object> args)
    {
        Open(args);
        var items = (Dictionary<string, object>)Parse(Unzip((string)args["index"]));
        foreach (object entry in List(items["dirs"]))
        {
            object[] item = List(entry);
            try { Directory.SetLastWriteTimeUtc(Full((string)item[0]), Stamp(Whole(item[2]))); }
            catch (Exception exc)
            {
                // 目录的时间不重要，被占用时不影响恢复
                if (!(exc is IOException || exc is UnauthorizedAccessException)) throw;
            }
        }
        var rows = new List<string>();
        foreach (string path in List(items["paths"]))
            rows.Add("[" + Quote(path) + "," + Text(Changed(Full(path))) + "]");
        using (var output = Zip((string)args["out"]))
            output.Write("[" + string.Join(",", rows) + "]");
        return "{}";
    }

    static List<Process> Running()
    {
        var found = new List<Process>();
        foreach (string name in Browsers) found.AddRange(Process.GetProcessesByName(name));
        return found;
    }

    // 先正常关闭浏览器，让它把登录状态写到文件里；关不掉的结束，不然文件一直被占用
    static string Quiesce(Dictionary<string, object> args)
    {
        foreach (var process in Running())
            try { process.CloseMainWindow(); }
            catch (Exception) { }
        var end = DateTime.UtcNow.AddSeconds(Whole(args["wait"]));
        while (Running().Count > 0 && DateTime.UtcNow < end) Thread.Sleep(100);
        foreach (var process in Running())
            try { process.Kill(); process.WaitForExit(2000); }
            catch (Exception) { }
        return "{\"left\":" + Text(Running().Count) + "}";
    }

    // ---------- 搜索（只有 Windows 版有，其他系统用 grep） ----------

    static void Find(string full, Regex name, List<string> found, string apart)
    {
        FileSystemInfo[] items;
        try { items = new DirectoryInfo(full).GetFileSystemInfos(); }
        catch (Exception) { return; }
        foreach (var item in items)
        {
            string path = full + "\\" + item.Name;
            if (Linked(item)) continue;
            if (!(item is DirectoryInfo)) { if (name.IsMatch(item.Name)) found.Add(path); }
            // 里面都是程序的缓存，很多；直接在里面搜索时不跳过
            else if (!string.Equals(path, apart, StringComparison.OrdinalIgnoreCase))
                Find(path, name, found, apart);
        }
    }

    static bool Binary(string full)
    {
        var head = new byte[8000];
        using (var file = new FileStream(full, FileMode.Open, FileAccess.Read,
                   FileShare.ReadWrite | FileShare.Delete))
            return Array.IndexOf(head, (byte)0, 0, file.Read(head, 0, head.Length)) >= 0;
    }

    static string Search(Dictionary<string, object> args)
    {
        Open(args);
        // 有的表达式遇到特定的文字会算上几年
        var pattern = new Regex((string)args["pattern"], RegexOptions.CultureInvariant,
            TimeSpan.FromSeconds(10));
        int before = (int)Whole(args["before"]), after = (int)Whole(args["after"]);
        int columns = (int)Whole(args["columns"]);
        long left = Whole(args["limit"]);
        var end = DateTime.UtcNow.AddSeconds(Whole(args["wait"]));
        var files = new List<string>();
        if (File.Exists(root)) files.Add(root);
        else if (!Directory.Exists(root)) throw new InvalidDataException("没有这个文件或文件夹");
        else Find(root, Glob((string)args["glob"]), files, @"\\?\"
            + Environment.GetEnvironmentVariable("USERPROFILE") + @"\AppData\Local");
        bool late = false;
        using (var output = new StreamWriter((string)args["out"], false, new UTF8Encoding(false)))
            foreach (string full in files)
            {
                if (left <= 0 || late) break;
                if (late = DateTime.UtcNow > end) break;
                string shown = full.Substring(4);
                var past = new Queue<string>();
                int number = 0, follow = 0;
                try
                {
                    if (Binary(full)) continue;
                    using (var file = new FileStream(full, FileMode.Open, FileAccess.Read,
                               FileShare.ReadWrite | FileShare.Delete, 1 << 16))
                    using (var reader = new StreamReader(file, new UTF8Encoding(false), true))
                    {
                        string line;
                        while (left > 0 && (line = reader.ReadLine()) != null)
                        {
                            number++;
                            if (number % 4096 == 0 && DateTime.UtcNow > end) { late = true; break; }
                            if (pattern.IsMatch(line))
                            {
                                int from = number - past.Count;
                                foreach (string x in past) Row(output, shown, "-", from++, x, columns);
                                past.Clear();
                                Row(output, shown, ":", number, line, columns);
                                follow = after;
                                left--;
                            }
                            else if (follow > 0)
                            {
                                Row(output, shown, "-", number, line, columns);
                                follow--;
                            }
                            else if (before > 0)
                            {
                                if (past.Count == before) past.Dequeue();
                                past.Enqueue(line);
                            }
                        }
                    }
                }
                catch (Exception exc)
                {
                    if (!(exc is IOException || exc is UnauthorizedAccessException)) throw;
                }
            }
        return late ? "{\"late\":true}" : "{\"late\":false}";
    }

    static void Row(StreamWriter output, string path, string mark, int number,
        string text, int columns)
    {
        if (text.Length > columns) text = text.Substring(0, columns);
        output.Write(path + mark + Text(number) + mark + text + "\n");
    }

    static void Run(string[] argv)
    {
        string result;
        try
        {
            var args = (Dictionary<string, object>)Parse(File.ReadAllText(argv[1]));
            switch (argv[0])
            {
                case "scan": result = Scan(args); break;
                case "pack": result = Pack(args); break;
                case "unpack": result = Unpack(args); break;
                case "seal": result = Seal(args); break;
                case "quiesce": result = Quiesce(args); break;
                case "search": result = Search(args); break;
                default: throw new ArgumentException("未知的动作");
            }
        }
        catch (InvalidDataException exc) { result = "{\"error\":" + Quote(exc.Message) + "}"; }
        catch (Exception exc)
        {
            result = "{\"error\":" + Quote(exc.GetType().Name + ": " + exc.Message) + "}";
        }
        Console.WriteLine(Mark + result);
    }

    static void Main(string[] argv)
    {
        try { Process.GetCurrentProcess().PriorityClass = ProcessPriorityClass.BelowNormal; }
        catch (Exception) { }
        // 目录很深时默认的 1 MiB 栈不够
        var thread = new Thread(() => Run(argv), 256 << 20);
        thread.Start();
        thread.Join();
    }
}
