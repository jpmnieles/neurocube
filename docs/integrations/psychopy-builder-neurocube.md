# Neurocube PsychoPy Experiment Integration

Use this guide after generating a Python experiment from PsychoPy Builder.
Builder-generated files are not Neurocube-ready by default and may need these integration edits.

## Module Naming

Use an importable Python filename:

```text
erp_core_with_stim.py
```

Do not use hyphens in the filename. Neurocube imports experiments dynamically as:

```python
importlib.import_module("neurocube.exps.<experiment_module>")
```

## Required `main()` Entry Point

Neurocube starts the experiment by calling `experiment.main()`. Add this wrapper near the end of the generated file, before the `if __name__ == '__main__':` block:

```python
def main(expInfo=expInfo):
    expInfo = showExpInfoDlg(expInfo=expInfo)
    thisExp = setupData(expInfo=expInfo)
    logFile = setupLogging(filename=thisExp.dataFileName)
    win = setupWindow(expInfo=expInfo)
    setupDevices(expInfo=expInfo, thisExp=thisExp, win=win)
    run(
        expInfo=expInfo,
        thisExp=thisExp,
        win=win,
        globalClock='float'
    )
    saveData(thisExp=thisExp)
    quit(thisExp=thisExp, win=win)
```

Keep the normal script entry point as well so the file can still be run directly.

## Fixed Display and Stimulus Sensor

The experiment uses a fixed `1920x1080` PsychoPy window:

```python
_winSize = [1920, 1080]
```

Open the experiment window on the secondary monitor:

```python
win = visual.Window(
    size=_winSize, fullscr=_fullScr, screen=1,
    ...
)
```

PsychoPy uses zero-based screen indices, so `screen=1` selects the second
display. This assumes the operating system reports the intended secondary
monitor at index 1.

Make the light-sensor size easy to adjust in one place. Define a single
pixel-size value near the experiment settings, then use it for both dimensions
and derive the lower-right position from it. The current Neurocube experiments
use 120 pixels:

```python
stim_light_sensor_size = 120
```

For the fixed `1920x1080` display, use this geometry for `stim_light_sensor`,
`white_light_sensor_ready`, and any matching `black_light_sensor_prepare`,
`black_light_sensor_ready`, and `black_light_sensor` components:

```python
stim_light_sensor = visual.Rect(
    win=win, name='stim_light_sensor',
    width=stim_light_sensor_size, height=stim_light_sensor_size,
    ori=0.0,
    pos=[960 - stim_light_sensor_size / 2,
        -540 + stim_light_sensor_size / 2],
    draggable=False, anchor='center',
    lineWidth=1.0,
    colorSpace='rgb', lineColor='white', fillColor='white',
    opacity=None, depth=-2.0, interpolate=True)
```

The stimulus rectangle must be included in the trial routine component list:

```python
components=[fixationTrial, black_light_sensor, stim_light_sensor, stim_text]
```

It is displayed for the required duration using the normal PsychoPy frame loop. Keep its onset and stop timestamps in the experiment data.

## LSL Marker Stream

Initialize one irregular string marker stream in `run()`:

```python
from mne_lsl.lsl import StreamInfo, StreamOutlet

info = StreamInfo(
    name='PsychoPy_Markers',
    stype='Markers',
    n_channels=1,
    sfreq=0.0,
    dtype='string',
    source_id='psychopy_trigger_stream'
)
outlet = StreamOutlet(info)
```

Neurocube expects the stream name `PsychoPy_Markers`.

Send markers for:

```python
outlet.push_sample([block_marker])       # block start
win.callOnFlip(outlet.push_sample, ["PSY_" + myText])  # stimulus onset
outlet.push_sample(["Experiment_End"])   # experiment completion
```

Stimulus markers must use `win.callOnFlip(...)` so the marker is synchronized with the display refresh.

## Trial Data

Record these values for every trial:

```python
thisExp.addData('myText', myText)
thisExp.addData('block_target', target_letter)
thisExp.addData('block_number', blocks.thisN + 1)
thisExp.addData('isi_duration', isi_dur)
```

This experiment has no trial keyboard response. Do not add `key_resp`,
`corrAns`, response-window polling, response markers, or response data fields
when those components are absent from the Builder export. Keep a generated
block-start keyboard such as `prepareBlock_key_resp` when it is present. Do not
reference a missing Builder component such as `fixation_isi`.

```python
prepareBlock_key_resp = keyboard.Keyboard(deviceName='defaultKeyboard')
```

## Neurocube Registration

Add the module to `src/neurocube/exps/__init__.py`:

```python
from . import erp_core_with_stim
```

Add it to the experiment selector in `src/neurocube/views.py`:

```python
self.experiments = {
    "ERP-CORE Active P3B Oddball Paradigm": "erp_core",
    "ERP-CORE with Stimulus Sensor": "erp_core_with_stim",
}
```

For `neurocube_erp_core.py`, register and select `neurocube_erp_core` using the
same pattern as the existing experiment modules.

## Validation Checklist

Before running from Neurocube:

- Compile the generated file with `python -m py_compile`.
- Confirm the file has a callable `main()` function.
- Confirm the module name uses underscores, not hyphens.
- Confirm `_winSize` is `[1920, 1080]`.
- Confirm all present light-sensor components, including
    `white_light_sensor_ready`, use `120x120` and
    `pos=[960 - 60, -540 + 60]` through `stim_light_sensor_size`.
- Confirm the LSL stream is named `PsychoPy_Markers`.
- Confirm stimulus onset uses `win.callOnFlip(...)` and sends `PSY_` plus the
    stimulus letter.
- Confirm `Experiment_End` is sent after the final block.
- Confirm no trial keyboard response was invented when the Builder export has no
    trial response component.
- Start LabRecorder before starting the experiment when XDF capture is required.

PsychoPy Builder may overwrite manual edits when regenerating the Python file, so reapply this checklist after every export.
