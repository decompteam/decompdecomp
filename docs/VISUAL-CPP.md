# Visual C++ builds for Windows PC games

This page is about Windows PC games only: 32-bit x86 and 64-bit x64 programs built with Microsoft Visual C++. It
says which builds of Visual C++ decompdecomp has, how it picks one for a game, and where the code that Visual C++
makes changes from one build to the next.

## Why the build matters

A function matches when the C an agent writes compiles to the same bytes as the game. Visual C++ changes the code it
makes from version to version, and sometimes from update to update. The same C, built with two builds, can give
different bytes. So decompdecomp builds each game with the build that made it, or the closest one it has.

A program says which Visual C++ made it in its Rich header: the version, and the build number of `cl.exe`. The
import reads it and picks a compiler:

1. The build the program names, if decompdecomp has it.
2. Otherwise, your own copy of that Visual C++, if you set one up in Setup (your Visual Studio's VC folder): the very
   build, or the nearest of your copies of the same version. A 64-bit game takes a copy's 64-bit compiler
   (`bin/x86_amd64` or `bin/amd64` up to 2015, `bin/Hostx86/x64` or `bin/Hostx64/x64` from 2017 on), so a copy
   without one can't build it, and a 32-bit game likewise takes its 32-bit compiler. Many Visual Studio 2005 editions
   and default installs left the x64 compilers out: Setup says when a copy has no 64-bit compiler, and installing
   that Visual C++ again with its x64 compilers gives it one.
3. Otherwise, the build whose code is nearest ("How alike the builds are" below), which for most is the closest build
   of the same version. 6.0's service packs build with 6.0, never with the Processor Pack; 2017's 15.3 to 15.7 with
   15.5 (14.12), 15.8 with 15.9 (14.16); 2019's 16.0 to 16.6 with 2017's 15.9, whose code is nearer theirs than the
   last 2019's (14.29).
4. A game built with a version decompdecomp doesn't have yet builds with the nearest version it has, by year, and
   the import says so: 2022 and 2026 with 2019. Its functions match only where the two compilers make the same code. Its
   own version, once decompdecomp has it, matches the rest. A 64-bit game builds with a 64-bit compiler: 2015's, 2017's
   15.9 or 2019's, or for 2005 to 2013 the nearest of those (2015's), unless step 2 finds your own copy.

On Linux and macOS, a copy of your own runs through wine when its `cl.exe` is Visual C++ 2015 or newer, or is itself
a 64-bit program (`bin/amd64`, `bin/Hostx64/...`); older 32-bit ones run under wibo. When a game, or one of its DLLs,
builds with a copy wine runs, the import says how to get wine before Ghidra runs, and makes wine's prefix before the
first build.

A 32-bit game is never given a 64-bit compiler (14.16-x64): the import, a project's Settings and `try_compiler`
offer a game only the compilers for its processor. In a project's Settings you can choose another compiler for a
file, and agents can try one with `try_compiler`.

The Rich header keeps only the build number, not the whole version. Some updates kept the build number of `cl.exe`
but changed the compiler behind it, so the Rich header can't tell them apart:

- Visual C++ 2005 RTM and SP1 are both build 50727. The import takes SP1, which most games of that time used. RTM
  stays available for a file or a game that needs it.
- Visual Studio .NET 2002 SP1 kept build 9466 of RTM.

Visual C++ 6.0's service packs are the other way around. `cl.exe` says 12.00.8804 for SP4, SP5, the Processor Pack and
SP6, but the programs they build say which one it was: 8799 is SP4, 8966 SP5, 9044 SP5 with the Processor Pack, and
9782 SP6. SP3 is a build of its own: its programs say 8447. The Processor Pack's `c2.dll` says 13.00.9044, .NET 2002's
version, and decompdecomp knows a copy of it by that.

## The builds decompdecomp has

| VS | Visual C++ | `cl.exe` build | Released | Pack |
| :-- | :-- | :-- | :-- | :-- |
| 6.0 | 6.0 (also used by SP1 and SP2) | 12.00.8168 | 1998 | `msvc` |
| 6.0SP5PP | 6.0 SP5 with the Processor Pack | 12.00.8804 (9044 in the Rich header) | 2000 | `msvc` |
| 7.0 | Visual Studio .NET 2002 | 13.00.9466 | 2002 | `msvc` |
| 7.1 | Visual Studio .NET 2003 | 13.10.3077 | 2003 | `msvc` |
| 8.0 | 2005 | 14.00.50727.42 | 2005 | `msvc2005` |
| 8.0SP1 | 2005 SP1 | 14.00.50727.762 | 2006 | `msvc2005` |
| 9.0 | 2008 | 15.00.21022.08 | 2007 | `msvc2005` |
| 9.0SP1 | 2008 SP1 | 15.00.30729.01 | 2008 | `msvc2005` |
| 10.0 | 2010 | 16.00.30319.01 | 2010 | `msvc2005` |
| 10.0SP1 | 2010 SP1 | 16.00.40219.01 | 2011 | `msvc2005` |
| 11.0 | 2012, its release candidate | 17.00.50522.1 | 2012 | `msvc2012` |
| 12.0 | 2013 Update 5 | 18.00.40629.0 | 2015 | `msvc2012` |
| 14.0 | 2015 Update 3, 32-bit | 19.00.24245.0 | 2016 | `msvc2015` |
| 14.0-x64 | 2015 Update 3, 64-bit | 19.00.24245.0 | 2016 | `msvc2015` |
| 14.12 | 2017 15.5, 32-bit | 19.12.25831.0 | 2017 | `msvc2015` |
| 14.16 | 2017 15.9, 32-bit | 19.16.27027.1 | 2019 | `msvc2015` |
| 14.16-x64 | 2017 15.9, 64-bit | 19.16.27027.1 | 2019 | `msvc2015` |
| 14.29 | 2019 16.11, 32-bit | 19.29.30133.0 | 2021 | `msvc2015` |
| 14.29-x64 | 2019 16.11, 64-bit | 19.29.30133.0 | 2021 | `msvc2015` |

2012 is its release candidate because no archive of the finished one was found that can be pinned and unpacked. It makes
nearly the same code (99.6%).

`src/decompnet/toolchains.toml` pins where each one comes from, with its checksum.

The packs up to 2010 run through wibo on Linux and macOS, and so do the linkers of .NET 2002 to 2008 for games built
with `/GL`; 2010's linker needs wine for such a game. wibo can't run Visual C++ 2012 and newer, so their packs run through
wine there, which you install yourself; installing a pack says how. Windows runs every pack natively. `msvc2012` also
brings the Windows 8.1 SDK, and `msvc2015` the Windows 10 SDK (10.0.17763). Each pack is named after the first version
it holds.

## Where the code changes

Some changes touch nearly every function. Others touch only rare code. A new default touches every function that
uses it: a game built with the old default can't match with the new compiler, and the other way around. These are
the documented changes that matter most for matching.

| Visual C++ | What changed | What it touches |
| :-- | :-- | :-- |
| .NET 2002 (7.0) | A new compiler generation. `/GS` (buffer security checks) is new, but off by default. | Every function |
| 2005 (8.0) | `/GS` and `/GR` are on by default. Named return value optimization (NRVO) at `/O1`, `/O2` and `/Ox`. New inline rules. `/G3` to `/G7` are gone: one "blended" model for all processors. `/fp` replaces `/Op`. | Every function |
| 2005 SP1 | Bug fixes in the code generator. | Rare code |
| 2008 (9.0) | Tuning for newer Intel processors is on by default, and can't be turned off. | Most functions |
| 2010 (10.0) | `/GS` protects more kinds of local buffers. | Functions with local arrays |
| 2012 | x86 code uses SSE2 by default (`/arch:SSE2`), not the x87 floating-point unit. Loops are vectorized automatically. | Every function with `float` or `double` math, and many loops |
| 2013 | More vectorization (loops with min and max, and straight-line code). The compiler tracks value ranges and removes branches it doesn't need. | Loops and code with many branches |
| 2015 | Function-level `static` variables get thread-safe initialization (`/Zc:threadSafeInit`). `delete` calls the sized form (`/Zc:sizedDealloc`). | C++ only: functions with local statics, and code that deletes objects |
| 2015 Update 3 | A new optimizer (SSA) is on by default. It rewrites arithmetic, comparisons and branches in the whole function. | Most functions |
| 2017 15.3 and 15.5 | The optimizer is reworked again: it runs before and after loop optimization, small functions are always inlined, and more branches become conditional moves. | Most functions |

The service packs before 2012 (6.0 SP3 to SP6, .NET 2002 SP1, .NET 2003 SP1) list only bug fixes. The 6.0 Processor
Pack's documents list intrinsics for SSE, SSE2 and 3DNow!, but it also brings another code generator (`c2.dll`), which
changes about half of all functions, whether they use the intrinsics or not.

## How alike the builds are

The same open-source C and C++ (about 3,200 functions; 1,355 for 6.0, which can't build it all) was compiled with each
build at `/O2`, and the code compared function by function. The numbers are the share of functions of 32 bytes or more
that came out the same. They say how alike two builds are, not how much of a game will match: an agent can often write
the C another way and get the game's bytes from another build.

| Builds | Same code |
| :-- | :-- |
| 6.0 and its SP3, SP4, SP5 or SP6 | 99.9% |
| 6.0 and SP5 with the Processor Pack | 48% |
| 2010 and 2010 SP1 | 100% |
| 2008 SP1 and 2010 SP1 | 61% |
| 2010 SP1 and 2012 | 2% |
| 2010 SP1 and 2013 | 2% |
| 2012's release candidate and 2012 (RTM or Update 4) | 99.6% |
| 2013 Update 4 and Update 5 | 100% |
| 2015 Update 3's builds 24210, 24245 and 24247 | 99.9% |
| 2012 and 2013 | 33% |
| 2013 and 2013 Update 5 | 97% |
| 2013 Update 5 and 2015 Update 3 | 60% |
| 2015 Update 3 and 2017 15.9 (14.16) | 50%; 44% in 64-bit code |
| 2017 15.3 (14.11), 15.5 (14.12), 15.6 (14.13) or 15.7 (14.14), and 15.9 | 53%, 66%, 67%, 73% |
| 2017 15.5 (14.12), and 15.3, 15.6 or 15.7 | 72%, 98%, 90% |
| 2017 15.8 (14.15) and 15.9 | 100% |
| 2017 15.9 and 2019's first (14.20) or last (14.29) | 90%, 70% |
| 2017 15.9 and 2019's 14.20, 14.24, 14.26 or 14.28 | 90%, 85%, 84%, 75% |
| 2019's last (14.29) and its 14.20, 14.24, 14.26 or 14.28 | 74%, 77%, 78%, 88% |
| 2019's last (14.29) and 2022's 14.30 or 14.44 | 81%, 73% |
| 2017 15.9 and 2022's 14.30 or 14.44 | 62%, 57% |

SSE2 alone doesn't explain 2012: built with `/arch:IA32`, without SSE2, it still shares only 10% with 2010 SP1.

## Builds that would help next

No public repository is known for 2022 (14.30 to 14.44) or 2026 (14.50). Your own copy builds those games. If you know
one, please [open an issue](https://github.com/decompteam/decompdecomp/issues).

## setup-msvc

[setup-msvc](https://github.com/jaenster/setup-msvc/) is a GitHub Action that installs one Visual C++ compiler in a
CI workflow. You ask for it by its exact `cl.exe` build, and the action runs `cl.exe` to check it got that one. It is
a separate project: decompdecomp doesn't use it.

It has nine builds, all for 32-bit x86: 6.0, .NET 2002, .NET 2003, 2005, 2005 SP1, 2008, 2008 SP1,
2010 and 2010 SP1. decompdecomp has all nine, with the same `cl.exe` build numbers ("The builds decompdecomp has"
above).

## Sources

- Visual C++ 2005: [Breaking changes in the Visual C++ 2005 compiler](https://learn.microsoft.com/en-us/previous-versions/visualstudio/visual-studio-2008/ms177253(v=vs.90)),
  [What's new 2003 through 2015](https://learn.microsoft.com/en-us/cpp/porting/visual-cpp-what-s-new-2003-through-2015)
- Visual C++ 2005 SP1: [VC2005 SP1 bug fixes: back end](https://devblogs.microsoft.com/cppblog/vc2005-sp1-bug-fixes-back-end/)
- `/GS`: [the Visual C++ team blog on /GS](https://devblogs.microsoft.com/cppblog/gs/)
- Visual C++ 2012: [SSE2 by default](https://learn.microsoft.com/en-au/windows-hardware/drivers/develop/avoiding-floating-point-errors-in-custom-build-environments),
  [What's new for Visual C++ in Visual Studio 2012](https://learn.microsoft.com/en-us/previous-versions/visualstudio/visual-studio-2012/hh409293(v=vs.110))
- Visual C++ 2013: [Performance with Visual C++ 2013](https://devblogs.microsoft.com/cppblog/performance-with-visual-c-2013/),
  [/arch in Visual Studio 2013](https://learn.microsoft.com/en-us/previous-versions/visualstudio/visual-studio-2013/7t5yh4fd(v=vs.120))
- Visual C++ 2015: [/Zc:threadSafeInit](https://learn.microsoft.com/en-us/cpp/build/reference/zc-threadsafeinit-thread-safe-local-static-initialization),
  [/Zc:sizedDealloc](https://learn.microsoft.com/en-us/cpp/build/reference/zc-sizeddealloc-enable-global-sized-dealloc-functions)
- Visual C++ 2015 Update 3: [Introducing a new, advanced Visual C++ code optimizer](https://devblogs.microsoft.com/cppblog/new-code-optimizer/)
- Visual C++ 2017: [MSVC code optimizer improvements in 15.5 and 15.3](https://devblogs.microsoft.com/cppblog/msvc-code-optimizer-improvements-in-visual-studio-2017-versions-15-5-and-15-3/),
  [What's new for C++ in Visual Studio 2017](https://learn.microsoft.com/en-us/cpp/overview/what-s-new-for-cpp-2017)
- Visual C++ 6.0 updates: [Product updates for Visual Studio 6.0](https://learn.microsoft.com/en-us/previous-versions/aa700916(v=msdn.10))
