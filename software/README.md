# CP3AI: Software

This folder holds the Python software that runs the automated cup pong table.
When a ball lands in a cup, the table moves that cup off the playing area with
a gantry under the table. It can also slide the remaining cups into a tighter
formation partway through a game.

## What the software does

The software is split into a **game engine**, which decides what has to move,
and **clients** that carry out those moves. One client is a simulator on your
screen and the other is the real table.

```mermaid
flowchart LR
    CV["Computer vision<br/>(UNO Q)"] -- "cup_hit {cup_id}" --> S
    App["iOS app"] <-- "state / commands" --> S
    S["server.py<br/>table server"] --> E["game_engine.py<br/>rules + move planning"]
    V["motion_viewer.py<br/>on-screen simulator"] --> E
    E --> P["movement_planner.py<br/>collision-free paths (A*)"]
    S -- "each move" --> G["gantry.py<br/>gantry (simulated for now)"]
```

For every hit cup, the engine:

1. **Checks the rules.** The cup must be in play and the gantry must not
   already be moving.
2. **Plans the moves.** It finds a path to a free parking slot on the left
   (`L1`–`L5`) or right (`R1`–`R5`) edge of the table that doesn't hit any
   other cup. If the cup is boxed in, the plan moves the blocking cups aside
   first and puts them back afterwards.
3. **Carries out the plan** one cup movement at a time, through whichever
   client is running it: an animation in the viewer, or the gantry on the
   real table.

**Formations.** A game starts as a 10-cup triangle (`triangle_10`) or a 6-cup
triangle (`triangle_6`). When 6, 5, 3 or 2 cups remain, the remaining cups
can be rearranged **once per game** into `triangle_6`, `backpack_kid_5`,
`triangle_3` or `vertical_2`.

**Cup IDs.** Cups are numbered the way the Arduino numbers them: bottom row
first, left to right, then the next row up. A hit cup leaves a gap in the
numbers. Cups are numbered again after a rearrangement.

### Files

| File | What it is |
|---|---|
| `motion_viewer.py` | On-screen simulator: click a cup to "hit" it and watch the planned moves. **Start here.** |
| `game_engine.py` | Game state and rules. Plans each action and carries it out. Has no display or hardware code. |
| `movement_planner.py` | Path finding (A*), parking slots, clearing blocked cups, rearrangement paths |
| `layouts.py` | Cup formations and their numbering |
| `config.py` | Cup, table and gantry workspace sizes in mm |
| `server.py`, `ws.py` | Table server for the real table: connects the CV, the iOS app and the gantry over WebSocket. See [`../docs/server.md`](../docs/server.md). |
| `gantry.py` | Gantry interface (`SimulatedGantry` until the real one exists) |
| `layout_viewer.py` | Older parking demo, from before movement planning existed |
| `tests/` | Unit tests |

---

## Running the motion viewer

`motion_viewer.py` opens a window showing the gantry's working area from
above. Click a cup to mark it hit and watch the planned movements play out.
It runs the same planning code as the real table, so you can test the rules
and paths without any hardware.

### 1. Requirements

- **Python 3.10 or newer.** Check with `python3 --version`.
- **OpenCV and NumPy**, used to draw the window. These are the only packages
  to install; the rest of the software uses the standard library only.
- A computer with a display: a Mac, Windows or Linux laptop, not the UNO Q.

### 2. Setup (once)

From the repository root, create a virtual environment inside `software/`
and install the two packages into it:

**macOS / Linux**

```sh
cd software
python3 -m venv .venv
source .venv/bin/activate
pip install opencv-python numpy
```

**Windows (PowerShell)**

```powershell
cd software
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install opencv-python numpy
```

Check that the install worked:

```sh
python -c "import cv2, numpy; print('OpenCV', cv2.__version__)"
```

> Install `opencv-python`, not `opencv-python-headless`. The headless build
> can't open windows.

### 3. Run it

Each time you open a new terminal, activate the environment first, then run
the viewer from inside `software/`:

```sh
cd software
source .venv/bin/activate        # Windows: .venv\Scripts\Activate.ps1
python motion_viewer.py
```

A window titled **Cup Pong Motion Viewer** opens. The terminal lists the
controls and then logs each move.

### 4. Controls

Click the viewer window first so that it receives your key presses.

| Input | Action |
|---|---|
| **1** | Start with `triangle_10` (only before the first move) |
| **2** | Start with `triangle_6` (default; only before the first move) |
| **Click a red cup** | Mark it as hit. The planned moves play out and the cup ends up in a parking slot. |
| **F** | Rearrange into the formation shown in the title bar (once per game) |
| **R** | Reset: put all the cups back in the starting formation |
| **Q** or **Esc** | Quit |

### 5. Reading the screen

The window shows the gantry workspace, 810 × 1219 mm, from above. The **back**
of the table is at the bottom, where the cups are racked, and the **front**
(toward the throwing player) is at the top.

| Drawn as | Means |
|---|---|
| 🔴 Red circle, numbered | A cup in play, labelled with its cup ID |
| 🟡 Yellow circle | The cup that is moving right now |
| 🔵 Light-blue line | The path of the current move |
| ⚫ Grey circle in a side slot | A parked (hit) cup, labelled with its cup ID |
| 🟢 Light-green circle, `L1`–`R5` | An empty parking slot |

The second line at the top is the status line. It shows the current
formation and what you can do next: choose a starting formation, press **F**
to rearrange, or that no rearrangements are left.

### 6. A walkthrough

<table>
  <tr>
    <td align="center"><img src="docs/images/start_triangle_10.png" width="220" alt="10-cup triangle racked at the back, all parking slots empty"></td>
    <td align="center"><img src="docs/images/moving_cup.png" width="220" alt="Cup 5 moving to slot R3 along a blue path"></td>
    <td align="center"><img src="docs/images/rearrange_offered.png" width="220" alt="Six cups left, four parked, title offers F: triangle_6"></td>
    <td align="center"><img src="docs/images/after_rearrange.png" width="220" alt="Remaining cups regrouped into a 6-cup triangle numbered 0 to 5"></td>
  </tr>
  <tr>
    <td align="center"><b>1.</b> Press <b>1</b> for a 10-cup triangle</td>
    <td align="center"><b>2.</b> Click cup 5</td>
    <td align="center"><b>3.</b> Hit cups until 6 are left</td>
    <td align="center"><b>4.</b> Press <b>F</b> to rearrange</td>
  </tr>
</table>

1. **Start.** The cups are racked at the back with all ten parking slots
   empty. Press **1** for `triangle_10` or **2** for `triangle_6`. The
   formation is fixed once any cup has moved.
2. **Hit a cup.** Click cup 5. It's boxed in, so the planner moves cups 6 and
   8 aside temporarily, slides cup 5 out to slot `R3` (as in the picture),
   and then puts 6 and 8 back. The terminal shows the plan:

   ```
   ------------------------------------
   Formation: triangle_10
   Selected cup ID: 5
   Cup 5: using hardcoded middle-cup strategy
   Cup 5: 5 movements, 2073.77 mm
   Total movements: 5
   Estimated gantry travel: 2073.77 mm
   Executing: Temporarily move cup 6 (cup 6)
   Executing: Temporarily move cup 8 (cup 8)
   Executing: Park cup 5 in R3 (cup 5)
   Executing: Restore cup 8 (cup 8)
   Executing: Restore cup 6 (cup 6)
   ```

3. **Keep playing.** Parked cups stay in their slots. When 6, 5, 3 or 2 cups
   remain, the status line offers a rearrangement, for example
   `F: triangle_6`.
4. **Rearrange (optional).** Press **F** and the remaining cups slide into the
   new formation and get new IDs. This is allowed once per game. To keep
   playing in the current shape instead, just click the next cup.

Press **R** at any time to start over.

<p align="center">
  <img src="docs/images/start_triangle_6.png" width="220" alt="Default 6-cup triangle">
  <br><sub>The default start: <code>triangle_6</code>, cups numbered 0–5</sub>
</p>

### 7. Troubleshooting

| Problem | Fix |
|---|---|
| `ModuleNotFoundError: No module named 'cv2'` | The environment isn't active. Run `source .venv/bin/activate` (Windows: `.venv\Scripts\Activate.ps1`) and try again. If it still fails, run `pip install opencv-python numpy`. |
| `ModuleNotFoundError: No module named 'config'` (or `game_engine`) | Run the viewer from inside the `software/` folder: `cd software` first. |
| Keys do nothing | Click the viewer window so it has focus. Key presses typed into the terminal don't reach it. |
| The window freezes for a few seconds after a click | Normal: the planner is searching for paths. It takes about 3 s for a direct park and about 8 s for a boxed-in cup on a laptop. The animation starts once planning finishes. |
| Clicking a cup does nothing | Only red (in-play) cups can be clicked. The terminal says why if a move isn't allowed. |
| Pressing 1 or 2 prints `Game already started` | The formation is fixed once a cup has moved. Press **R** to reset, then choose again. |
| `cv2.error ... The function is not implemented` | You have the headless OpenCV build. Run `pip uninstall opencv-python-headless`, then `pip install opencv-python`. |
| PowerShell won't run `Activate.ps1` | Run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, then activate again. |

---

## Other things you can run

All of these run from inside `software/`.

**Tests**

```sh
python -m unittest discover -s tests -v
```

**Table server.** This is what runs on the UNO Q. It needs no installed
packages. With a simulated gantry, you can type commands such as `hit 3` into
its terminal or connect the iOS app.

```sh
python server.py
```

See [`../docs/server.md`](../docs/server.md) for the full guide and
[`../docs/websocket-protocol.md`](../docs/websocket-protocol.md) for the
messages.

**Check the formations**

```sh
python layouts.py
```
