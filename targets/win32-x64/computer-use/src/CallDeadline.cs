using System;
using System.Diagnostics;
using System.Threading;

namespace ComputerUse {
    // UI Automation providers can block inside unmanaged code. The caller owns
    // the deadline; the worker may finish later, using only its retired session.
    internal sealed class CallDeadline {
        const int Budget = 15000;
        [ThreadStatic] internal static CallDeadline Current;
        readonly object gate = new object();
        readonly Stopwatch elapsed = Stopwatch.StartNew();
        long deadline=Budget;
        volatile bool canceled;
        Result result;
        Action retire, finishActivity;

        internal static Result Run(Func<Result> work) {
            var call = new CallDeadline();
            int? ticket = StopControl.Ticket;
            var worker = new Thread(() => {
                Current = call;
                StopControl.Ticket = ticket;
                Result value = work();
                lock (call.gate) {
                    call.result = value;
                    Monitor.PulseAll(call.gate);
                }
            }) { IsBackground = true };
            worker.SetApartmentState(ApartmentState.MTA);
            worker.Start();
            return call.Wait();
        }

        Result Wait() {
            lock (gate) {
                while (result == null) {
                    if (!elapsed.IsRunning) {
                        Monitor.Wait(gate);
                        continue;
                    }
                    long remaining = deadline - elapsed.ElapsedMilliseconds;
                    if (remaining <= 0) {
                        Cancel();
                        return Result.Failed("The application is not responding. The operation timed out. Read the window again.");
                    }
                    Monitor.Wait(gate, (int)remaining);
                }
                return result;
            }
        }
        void Cancel() {
            if(canceled)return;
            canceled=true;
            if(retire!=null)retire();
            if(finishActivity!=null)finishActivity();
        }

        internal static void Check() {
            if (Current != null && Current.canceled)
                throw new Refused("The application is not responding. The operation timed out.");
        }

        internal static void RetireOnTimeout(Action release) {
            var call = Current;
            if (call == null) return;
            lock (call.gate) {
                Check();
                call.retire = release;
            }
        }

        internal static void FinishOnTimeout(Action finish) {
            var call = Current;
            if (call == null) return;
            lock (call.gate) {
                if (call.canceled && finish != null) finish();
                else call.finishActivity = finish;
            }
        }

        sealed class Stage : IDisposable {
            readonly CallDeadline call;
            readonly long previous;
            internal Stage(CallDeadline call,int milliseconds) {
                this.call=call;
                lock(call.gate) {
                    Check();
                    previous=call.deadline;
                    call.deadline=Math.Min(previous,call.elapsed.ElapsedMilliseconds+milliseconds);
                    Monitor.PulseAll(call.gate);
                }
            }
            public void Dispose() {
                lock(call.gate) {
                    if(call.elapsed.ElapsedMilliseconds>=call.deadline)call.Cancel();
                    else if(!call.canceled)call.deadline=previous;
                    Monitor.PulseAll(call.gate);
                }
                Check();
            }
        }
        internal static IDisposable LimitStage(int milliseconds) {
            return Current==null ? null : new Stage(Current,milliseconds);
        }

        // Human authorization has its own timeout and does not consume the UI budget.
        internal static T AwaitUser<T>(Func<T> ask) {
            var call = Current;
            if (call == null) return ask();
            lock (call.gate) {
                Check();
                call.elapsed.Stop();
                Monitor.PulseAll(call.gate);
            }
            try { return ask(); }
            finally {
                lock (call.gate) {
                    call.elapsed.Start();
                    Monitor.PulseAll(call.gate);
                }
            }
        }
    }
}
