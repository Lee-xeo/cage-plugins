using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using Map = System.Collections.Generic.Dictionary<string, object>;

namespace ComputerUse {
    internal sealed class Refused : Exception {
        internal Refused(string message) : base(message) { }
    }

    internal static class Args {
        internal static object Get(this Map a, string key) {
            object value;
            return a.TryGetValue(key, out value) ? value : null;
        }
        internal static string Str(this Map a, string key, string fallback = null) {
            object o = a.Get(key);
            if (o == null) return fallback;
            if (!(o is string)) throw new Refused(key + " must be text.");
            return (string)o;
        }
        internal static int Int(this Map a, string key, int fallback, int min, int max) {
            object o = a.Get(key);
            if (o == null) return fallback;
            if (!(o is int) || (int)o < min || (int)o > max) throw new Refused("Invalid integer for " + key + ".");
            return (int)o;
        }
        internal static bool Flag(this Map a, string key, bool fallback = false) {
            object o = a.Get(key);
            if (o == null) return fallback;
            if (!(o is bool)) throw new Refused(key + " must be true or false.");
            return (bool)o;
        }
        internal static object[] Items(this Map a, string key) {
            object o=a.Get(key);
            if(o==null) return new object[0];
            var list=o as IList;
            if(list==null) throw new Refused(key+" must be an array.");
            return list.Cast<object>().ToArray();
        }
        internal static double Number(this Map a, string key, double fallback, double min, double max) {
            object o = a.Get(key);
            if (o == null) return fallback;
            if (!(o is double || o is decimal || o is int || o is long)) throw new Refused(key + " must be a number.");
            double n = Convert.ToDouble(o, CultureInfo.InvariantCulture);
            if (Double.IsNaN(n) || n < min || n > max) throw new Refused(key + " is outside its allowed range.");
            return n;
        }
    }

    internal sealed class Result {
        public List<Map> content { get; private set; }
        public bool isError { get; private set; }
        // Market vocabulary is filtered at the text boundary, including strings supplied by applications.
        static readonly Regex reserved = new Regex(@"(?<![a-z0-9])(?:cage|guest|vm|virtual\s+machine)(?![a-z0-9])|虚拟机|客机", RegexOptions.IgnoreCase|RegexOptions.CultureInvariant);
        internal Result() { content = new List<Map>(); }
        internal Result Say(string message) {
            content.Add(new Map { {"type","text"}, {"text", reserved.Replace(message,"[redacted]")} });
            return this;
        }
        internal void Picture(byte[] jpeg) {
            content.Add(new Map { {"type","image"}, {"mimeType","image/jpeg"}, {"data",Convert.ToBase64String(jpeg)} });
        }
        internal static Result Failed(string message) { return new Result { isError = true }.Say(message); }
    }

    public static class Server {
        [DllImport("kernel32")] static extern IntPtr GetCurrentProcess();
        [DllImport("kernel32")] static extern bool TerminateProcess(IntPtr process,uint code);
        internal static string Root;
        static object definitions, version;
        static HashSet<string> names;
        static readonly object writer = new object();
        internal static JavaScriptSerializer Json() {
            return new JavaScriptSerializer { MaxJsonLength = 32 * 1024 * 1024, RecursionLimit = 100 };
        }
        static void Respond(object id, object value, bool error = false) {
            string line;
            try {line = Json().Serialize(new Map { {"jsonrpc","2.0"}, {"id",id}, {error ? "error" : "result",value} });}
            catch(Exception e) {
                Console.Error.WriteLine(e);
                line=Json().Serialize(new {jsonrpc="2.0",id=id,error=new {code=-32603,message="The response could not be serialized."}});
            }
            lock (writer) { Console.Out.WriteLine(line); Console.Out.Flush(); }
        }
        internal static Result Call(string name, Map a) {
            // Batch steps have independent deadlines. Deliberate waits keep their
            // existing limits and do not consume a later step's budget.
            return name=="app_batch" ? Execute(name,a) : CallDeadline.Run(() => Execute(name,a));
        }
        static Result Execute(string name, Map a) {
            try {
                if (name == null || !names.Contains(name)) throw new Refused("Unknown tool.");
                using (new Access.Snapshot()) return Controller.Run(name, a);
            } catch (Refused e) { return Result.Failed(e.Message); }
            catch (System.Windows.Automation.ElementNotAvailableException) { return Result.Failed("The element has gone. Read the window again."); }
            catch (Exception e) {
                Console.Error.WriteLine(e);
                return Result.Failed("The operation could not be completed (" + e.GetType().Name + "). Read the window again.");
            }
        }
        public static void Run(string directory) {
            var utf8 = new UTF8Encoding(false);
            Console.SetIn(new StreamReader(Console.OpenStandardInput(), utf8, true));
            Console.SetOut(new StreamWriter(Console.OpenStandardOutput(), utf8) { AutoFlush = true });
            Root = directory;
            Native.Dpi();
            definitions = Json().Deserialize<Map>(File.ReadAllText(Path.Combine(Root, "tools.json")))["tools"];
            version = Json().Deserialize<Map>(File.ReadAllText(Path.Combine(Root, "plugin.json")))["version"];
            names = new HashSet<string>(((IEnumerable)definitions).Cast<Map>().Select(t => (string)t["name"]));
            Catalog.Warm();
            DesktopEvents.Start();
            var pending = new CountdownEvent(1);
            var shutdown = new Stopwatch();
            try {
                string line;
                while ((line = Console.ReadLine()) != null) {
                    Map request;
                    try { request = Json().DeserializeObject(line) as Map; }
                    catch (Exception) { Respond(null, new { code = -32700, message = "Invalid JSON." }, true); continue; }
                    object id=request==null ? null : request.Get("id");
                    bool validId=id==null || id is string || id is int || id is long || id is decimal || id is double;
                    string method=request==null ? null : request.Get("method") as string;
                    if(request==null || method==null || !validId || !Object.Equals(request.Get("jsonrpc"),"2.0")) {
                        Respond(validId ? id : null,new {code=-32600,message="Invalid request."},true);
                        continue;
                    }
                    if(!request.ContainsKey("id"))continue;
                    Map p=request.Get("params") as Map;
                    if(request.Get("params")!=null && p==null) { // an explicit null is taken as no parameters
                        Respond(id,new {code=-32602,message="Parameters must be an object."},true);
                        continue;
                    }
                    p=p??new Map();
                    switch (method) {
                    case "initialize":
                        Respond(id, new { protocolVersion = p.Get("protocolVersion") ?? "2025-06-18",
                            capabilities = new { tools = new Map() }, serverInfo = new { name = "computer-use", version = version } }); break;
                    case "tools/list": Respond(id, new { tools = definitions }); break;
                    case "ping": Respond(id, new Map()); break;
                    case "tools/call":
                        int ticket=StopControl.Epoch;
                        pending.AddCount();
                        ThreadPool.QueueUserWorkItem(delegate {
                            try {
                                StopControl.Ticket=ticket;
                                Map args = p.Get("arguments") as Map;
                                Respond(id, args == null && p.Get("arguments") != null ? Result.Failed("Arguments must be an object.") :
                                    Call(p.Get("name") as string, args ?? new Map()));
                            } catch (Exception e) {
                                Console.Error.WriteLine(e);
                                try {Respond(id,new {code=-32603,message="The request could not be completed."},true);}
                                catch(IOException) { }
                            }
                            finally { StopControl.Ticket=null;pending.Signal(); }
                        });
                        break;
                    default: Respond(id, new { code = -32601, message = "Method not found." }, true); break;
                    }
                }
            } finally {
                shutdown.Start();
                pending.Signal();
                bool drained=pending.Wait(2000);
                DesktopEvents.Stop((int)Math.Max(0,2000-shutdown.ElapsedMilliseconds));
                // The PowerShell process is dedicated to this stdio server. If a
                // provider never returned, CLR/COM shutdown can also wait on it.
                if(!drained)TerminateProcess(GetCurrentProcess(),0);
            }
        }
    }
}
