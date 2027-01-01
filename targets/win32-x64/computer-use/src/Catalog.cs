using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Threading;

namespace ComputerUse {
    internal sealed class Installed {
        internal string Name, Id, File, Link, Arguments;
        internal string Exe { get { return Path.GetFileName(File ?? ""); } }
        internal App Identity() {
            bool packaged=!String.IsNullOrEmpty(Id) && Id.Contains("!");
            return new App{Id=packaged||String.IsNullOrEmpty(File)?Id??"":"",
                Path=String.IsNullOrEmpty(File)?Name+".exe":File};
        }
    }
    internal static class Catalog {
        static readonly object gate = new object();
        static readonly ConcurrentDictionary<string,string> names=new ConcurrentDictionary<string,string>(StringComparer.OrdinalIgnoreCase);
        static readonly List<Installed> empty=new List<Installed>();
        static List<Installed> cache;
        static DateTime expires;
        static bool refreshing;
        static void Release(object o) { if (o!=null && Marshal.IsComObject(o)) Marshal.FinalReleaseComObject(o); }
        internal static string DisplayName(App app) {
            bool packaged=app.Id.IndexOf('!')>=0;
            string key=packaged ? app.Id : app.Path;
            string name;
            if(names.TryGetValue(key,out name))return name;
            var entries=All(false);
            name=FindDisplayName(app,entries,packaged);
            // A cold-start fallback is provisional until the name database arrives.
            if(Object.ReferenceEquals(entries,empty))return name;
            return names.GetOrAdd(key,name);
        }
        static string FindDisplayName(App app,List<Installed> entries,bool packaged) {
            Installed entry = null;
            var items=entries.Where(item=>!String.IsNullOrWhiteSpace(item.Name));
            if(packaged)entry=items.FirstOrDefault(item=>SameName(item.Id,app.Id));
            else entry=items.FirstOrDefault(item=>item.Link!=null && SameName(item.File,app.Path));
            if (entry != null) return Tools.OneLine(entry.Name.Trim());

            if (Path.IsPathRooted(app.Path)) {
                try {
                    var version = FileVersionInfo.GetVersionInfo(app.Path);
                    string name = String.IsNullOrWhiteSpace(version.FileDescription) ? version.ProductName : version.FileDescription;
                    if (!String.IsNullOrWhiteSpace(name)) return Tools.OneLine(name.Trim());
                } catch (IOException) { }
                catch (UnauthorizedAccessException) { }
                catch (Win32Exception) { }
            }
            return Path.GetFileNameWithoutExtension(app.Path);
        }

        static bool SameName(string a, string b) { return String.Equals(a, b, StringComparison.OrdinalIgnoreCase); }

        internal static void Warm() {All(false);}
        internal static List<Installed> All(bool waitForFirst=true) {
            lock (gate) {
                if(!refreshing && DateTime.UtcNow>=expires) {
                    refreshing=true;
                    var worker=new Thread(Refresh) {IsBackground=true};
                    worker.SetApartmentState(ApartmentState.MTA);
                    worker.Start();
                }
                while(waitForFirst && cache==null && refreshing) {
                    CallDeadline.Check();
                    Monitor.Wait(gate,100);
                }
                return cache??empty;
            }
        }
        static void Refresh() {
            List<Installed> items=null;
            try {
                Native.Dpi();
                items=Scan();
            } catch(Exception ex) {Console.Error.WriteLine("Installed applications: "+ex.Message);}
            finally {
                lock(gate) {
                    if(items!=null)cache=items;
                    expires=DateTime.UtcNow.AddSeconds(items==null ? 10 : 60);
                    refreshing=false;
                    Monitor.PulseAll(gate);
                }
            }
        }
        static List<Installed> Scan() {
                var items=new List<Installed>();
                dynamic shell=null, folder=null, entries=null, links=null;
                try {
                    shell=Activator.CreateInstance(Type.GetTypeFromProgID("Shell.Application"));
                    folder=shell.NameSpace("shell:AppsFolder");
                    if (folder!=null) {
                        entries=folder.Items();
                        int count=entries.Count;
                        for(int i=0;i<count;i++) {
                            dynamic item=entries.Item(i);
                            try {
                                string id=Convert.ToString(item.ExtendedProperty("System.AppUserModel.ID"));
                                string file=Convert.ToString(item.ExtendedProperty("System.Link.TargetParsingPath"));
                                if (id.Length>0 || file.Length>0) items.Add(new Installed {Name=item.Name, Id=id, File=file});
                            } catch (COMException) { } finally { Release(item); }
                        }
                    }
                    links=Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
                    foreach(var where in new[]{Environment.SpecialFolder.Programs,Environment.SpecialFolder.CommonPrograms}) {
                        foreach(string path in Shortcuts(Environment.GetFolderPath(where))) {
                            dynamic link=null;
                            try {
                                link=links.CreateShortcut(path);
                                string file=link.TargetPath;
                                if (!String.IsNullOrEmpty(file)) items.Add(new Installed {Name=Path.GetFileNameWithoutExtension(path),
                                    File=file, Link=path, Id="", Arguments=link.Arguments});
                            } catch(COMException) { } finally { Release(link); }
                        }
                    }
                } finally { Release(links); Release(entries); Release(folder); Release(shell); }
                return items;
        }
        static List<string> Shortcuts(string root) {
            var result=new List<string>();
            var pending=new Stack<string>(); pending.Push(root);
            while(pending.Count>0) {
                string d=pending.Pop();
                try {
                    result.AddRange(Directory.GetFiles(d,"*.lnk"));
                    foreach (string child in Directory.GetDirectories(d))
                        if ((File.GetAttributes(child)&FileAttributes.ReparsePoint)==0) pending.Push(child);
                } catch (UnauthorizedAccessException) { } catch (IOException) { }
            }
            return result;
        }
    }
}
