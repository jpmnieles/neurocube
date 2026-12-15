import time
import multiprocessing as mp
import queue
import importlib
import numpy as np
from typing import Any, Optional, Dict
from datetime import datetime

import serial.tools.list_ports
from brainflow.board_shim import BoardShim, BrainFlowInputParams, BoardIds, BrainFlowPresets
from mne_lsl.lsl import StreamInfo, StreamOutlet

from typing import Literal
from pydantic import BaseModel


STOP_BYTE_DIGITAL = 193


class CmdMsg(BaseModel):
    target: Literal["EEG", "EMOTIBIT"]
    action: Literal["OPEN_DEVICE", "CLOSE_DEVICE",
                    "START_STREAM", "STOP_STREAM",
                    "START_RECORD", "STOP_RECORD", 
                    "IMPEDANCE MODE", "EXIT"]
    data: Optional[Dict[str, Any]] = None   # Additional parameters (e.g., sample rate, channels)

class StatusMpMsg(BaseModel):
    source: Literal["EEG", "EMOTIBIT", "PSYCHOPY"]
    state: Literal["OPEN_DEVICE", "CLOSE_DEVICE",
                   "START_STREAM", "STOP_STREAM",
                   "START_RECORD", "STOP_RECORD", 
                   "IMPEDANCE MODE", "START", "ERROR", "EXIT"]
    message: Optional[str] = None  # Error Trace
    data: Optional[Dict[str, Any]] = None   # Payload (e.g., battery level, impedance values)


def find_cyton_port():
    """Automatically discover the OpenBCI Cyton USB Dongle serial port."""
    # Standard FTDI FT230X identifiers used by OpenBCI
    CYTON_VID = 0x0403
    CYTON_PID = 0x6015

    ports = serial.tools.list_ports.comports()
    for port in ports:
        # OpenBCI dongles typically use FTDI chips (FT231X or similar)
        # Checking the description or manufacturer strings for matches
        
        # Strategy 1: Check by exact Vendor and Product ID
        if port.vid == CYTON_VID and port.pid == CYTON_PID:
            return port.device
        
        # Strategy 2: Fallback check for common string identifiers (useful across different OS)
        desc = port.description.lower()
        hwid = port.hwid.lower()
        if "ftdi" in desc or "usb" in desc or "ft231x" in hwid:
            print(f"Found potential OpenBCI Dongle: {port.device} ({port.description})")
            return port.device
            
    raise RuntimeError("Could not automatically find the OpenBCI Cyton USB Dongle")


def eeg_process(cmd_queue: mp.Queue, status_queue: mp.Queue, is_demo):
    # Process Initialization
    process_id = "EEG"
    print(f'[{process_id}] Process Starting')
    is_streaming = False
    in_impedance_mode = False

    try:
        # Brainflow Initialization
        if not is_demo: 
            BOARD_ID = BoardIds.CYTON_DAISY_BOARD.value
            SAMPLING_RATE = BoardShim.get_sampling_rate(BOARD_ID)
            EEG_CHANNELS = BoardShim.get_eeg_channels(BOARD_ID)
            NUM_EEG_CH = len(EEG_CHANNELS)
            OTHER_CHANNELS = BoardShim.get_other_channels(BOARD_ID)

        else:
            BOARD_ID = BoardIds.SYNTHETIC_BOARD.value
            SAMPLING_RATE = BoardShim.get_sampling_rate(BOARD_ID)
            EEG_CHANNELS = BoardShim.get_eeg_channels(BOARD_ID)
            NUM_EEG_CH = len(EEG_CHANNELS)
            OTHER_CHANNELS = []
                                            
        # Initialization
        CHUNK_SIZE = 2
        POLLING_TIME = 1.0/SAMPLING_RATE  # How fast is the Process being polled

        # MNE-LSL Initialization
        LSL_STREAM_NAME = "EEG_Board"
        info_eeg = StreamInfo(
            LSL_STREAM_NAME, 'EEG', NUM_EEG_CH, SAMPLING_RATE,
            'float32', source_id='123'
        )
        info_eeg.set_channel_names([f"EEG_{channel_num + 1}" for channel_num in range(NUM_EEG_CH)])
        outlet_stream = StreamOutlet(info_eeg)
        gpio_outlet = None
        gpio_marker_outlet = None
        if OTHER_CHANNELS:
            info_gpio = StreamInfo(
                "GPIO_Digital",
                "GPIO",
                2,
                SAMPLING_RATE,
                "float32",
                source_id="neurocube_gpio_digital",
            )
            info_gpio.set_channel_names(["D12", "D13"])
            gpio_outlet = StreamOutlet(info_gpio)
            info_gpio_markers = StreamInfo(
                "GPIO_Markers",
                "Markers",
                1,
                0.0,
                "string",
                source_id="neurocube_gpio_markers",
            )
            gpio_marker_outlet = StreamOutlet(info_gpio_markers)
        previous_gpio_bits = [None, None]

        def configure_digital_mode() -> None:
            if not OTHER_CHANNELS:
                return
            board.config_board("/0")
            time.sleep(0.25)
            board.config_board("/3")
            time.sleep(0.25)

        def verify_digital_mode(timeout_s: float = 1.5) -> tuple[bool, int | None]:
            if not OTHER_CHANNELS:
                return True, None
            deadline = time.time() + timeout_s
            last_seen = None
            stop_byte_channel = OTHER_CHANNELS[0]
            while time.time() < deadline:
                sample = board.get_current_board_data(10)
                if sample.shape[1] > 0:
                    last_seen = int(round(sample[stop_byte_channel, -1]))
                    if last_seen == STOP_BYTE_DIGITAL:
                        return True, last_seen
                time.sleep(0.05)
            return False, last_seen
        
        while True:
            try:
                cmd = cmd_queue.get_nowait()
                action = cmd.get("action")

                ### Device Commands ###
                if action == "OPEN_DEVICE":
                    
                    if not is_demo:
                        detected_port = find_cyton_port()
                        params = BrainFlowInputParams()
                        params.serial_port = detected_port
                        board = BoardShim(BOARD_ID, params)
                    else:
                        board = BoardShim(BOARD_ID, BrainFlowInputParams())

                    if not board.is_prepared():
                        board.prepare_session()
                        configure_digital_mode()
                        status_queue.put(StatusMpMsg(source=process_id,
                                                     message="OpenBCI device opened in digital read mode",
                                                     state=action).model_dump())
                
                elif action == "CLOSE_DEVICE":
                    board.release_session()
                    is_streaming = False
                    in_impedance_mode = False
                    status_queue.put(StatusMpMsg(source=process_id,
                                                 message= "OpenBCI device successfully closed",
                                                 state=action).model_dump())
                
                elif action == "START_STREAM":
                    configure_digital_mode()
                    board.start_stream()
                    is_streaming = True
                    in_impedance_mode = False
                    digital_ok, seen_byte = verify_digital_mode()
                    if not digital_ok and OTHER_CHANNELS:
                        board.stop_stream()
                        configure_digital_mode()
                        board.start_stream()
                        digital_ok, seen_byte = verify_digital_mode()

                    if digital_ok:
                        board.get_board_data()
                        status_message = (
                            "OpenBCI device started in digital read mode "
                            f"(stop byte {STOP_BYTE_DIGITAL} / 0xC1)"
                        )
                        status_queue.put(
                            StatusMpMsg(
                                source=process_id,
                                message=status_message,
                                state=action,
                            ).model_dump()
                        )
                    else:
                        is_streaming = False
                        board.stop_stream()
                        status_queue.put(
                            StatusMpMsg(
                                source=process_id,
                                message=(
                                    "Unable to confirm digital read mode: "
                                    f"expected stop byte {STOP_BYTE_DIGITAL} / 0xC1, "
                                    f"saw {seen_byte}"
                                ),
                                state="ERROR",
                            ).model_dump()
                        )
                
                elif action == "STOP_STREAM":
                    board.stop_stream()
                    is_streaming = False
                    in_impedance_mode = False
                    status_queue.put(StatusMpMsg(source=process_id,
                                                 message= "OpenBCI device stopped streaming raw data",
                                                 state=action).model_dump())
                
                elif action == "START_RECORD":
                    now = datetime.now()
                    timestamp = now.strftime("%Y-%m-%d_%H-%M-%S")
                    filename = f"brainflow_raw_{timestamp}.csv"
                    board.start_stream(f"file://raw/{filename}:w")  # Saving to a file
                    is_streaming = True
                    in_impedance_mode = False
                    status_queue.put(StatusMpMsg(source=process_id, 
                                                 message=f"OpenBCI device started streaming and recording raw data at {filename}",
                                                 state=action).model_dump())
                
                elif action == "STOP_RECORD":
                    board.stop_stream()
                    is_streaming = False
                    in_impedance_mode = False
                    status_queue.put(StatusMpMsg(source=process_id, 
                                                 message=f"OpenBCI device stopped streaming and saved raw data at {filename}",
                                                 state=action).model_dump())
                    
                elif action == "IMPEDANCE_MODE":
                    is_streaming = False
                    in_impedance_mode = True
                    status_queue.put(StatusMpMsg(source=process_id,
                                                 message=f"OpenBCI device is in impedance mode",
                                                 state=action).model_dump())

                elif action == "EXIT":
                    break
                    
            except queue.Empty:
                pass

            except Exception as e:
                status_queue.put(StatusMpMsg(source=process_id, state="ERROR",
                                        message=str(e)).model_dump())

            # Data Ingestion and Streaming Modes
            if is_streaming:  # Mode
                if board.get_board_data_count() >= CHUNK_SIZE:
                    data = board.get_board_data()  # Get data from Brainflow hardware. With flushing (destructive read)
                    eeg_data = np.ascontiguousarray(data[EEG_CHANNELS].T.astype(np.float32, copy=False))
                    outlet_stream.push_chunk(eeg_data)  # Pushing Chunk Size Data to LSL Network
                    if gpio_outlet is not None:
                        digital_mask = (
                            np.round(data[OTHER_CHANNELS[0]]).astype(np.int32)
                            == STOP_BYTE_DIGITAL
                        )
                        gpio_data = np.column_stack(
                            (
                                np.where(digital_mask, data[OTHER_CHANNELS[2]] > 0.5, False),
                                np.where(digital_mask, data[OTHER_CHANNELS[3]] > 0.5, False),
                            )
                        ).astype(np.float32)
                        gpio_outlet.push_chunk(gpio_data)
                        for sample_index, is_digital in enumerate(digital_mask):
                            if not is_digital:
                                previous_gpio_bits = [None, None]
                                continue

                            current_gpio_bits = [
                                int(data[OTHER_CHANNELS[2], sample_index] > 0.5),
                                int(data[OTHER_CHANNELS[3], sample_index] > 0.5),
                            ]
                            if gpio_marker_outlet is not None:
                                if previous_gpio_bits[0] == 1 and current_gpio_bits[0] == 0:
                                    gpio_marker_outlet.push_sample(["D12"])
                                if previous_gpio_bits[1] == 1 and current_gpio_bits[1] == 0:
                                    gpio_marker_outlet.push_sample(["keypress"])
                            previous_gpio_bits = current_gpio_bits
            
            elif in_impedance_mode:   
                in_impedance_mode = False  # Trigger only impedance mode one-time

            # Throttling to keep CPU usage low
            time.sleep(POLLING_TIME) 


    except Exception as e:
        status_queue.put(StatusMpMsg(source=process_id, state="ERROR",
                                   message=str(e)).model_dump())
    
    finally:
        del outlet_stream
        if gpio_outlet is not None:
            del gpio_outlet
        if gpio_marker_outlet is not None:
            del gpio_marker_outlet
        if is_streaming:
            board.stop_stream()
        try:
            if board.is_prepared():
                board.release_session()
        except:
            pass
        status_queue.put(StatusMpMsg(source=process_id, state="EXIT",
                                   message="Exiting Process").model_dump())
        

def emotibit_process(cmd_queue: mp.Queue, status_queue: mp.Queue, is_demo):
    # Process Initialization
    process_id = "EMOTIBIT"
    print(f'[{process_id}] Process Starting')
    is_streaming = False

    try:
        # Brainflow Initialization
        if not is_demo: # HW Data
            BOARD_ID = BoardIds.EMOTIBIT_BOARD.value
            # ----- PPG -----#
            AUX_SAMPLING_RATE = 100  # Emotibit Firmware 100 Hz PPG
            PPG_CHANNELS = BoardShim.get_ppg_channels(BOARD_ID, BrainFlowPresets.AUXILIARY_PRESET)
            NUM_PPG_CH = len(PPG_CHANNELS)
            # ----- EDA/TEMP -----#
            ANC_SAMPLING_RATE = BoardShim.get_sampling_rate(BOARD_ID, BrainFlowPresets.ANCILLARY_PRESET)  # Emotibit Firmware 15 Hz (EDA: 15 Hz, Temp: 7.5 Hz)
            EDA_CHANNEL = BoardShim.get_eda_channels(BOARD_ID, BrainFlowPresets.ANCILLARY_PRESET)
            TEMP_CHANNEL = BoardShim.get_temperature_channels(BOARD_ID, BrainFlowPresets.ANCILLARY_PRESET)  # Only choose the Medical Grade Thermal Sensor
            ANC_CHANNELS = EDA_CHANNEL + TEMP_CHANNEL
            NUM_ANC_CH = len(ANC_CHANNELS)

        else:  # Demo Data
            BOARD_ID = BoardIds.SYNTHETIC_BOARD.value
            # ----- PPG -----#
            AUX_SAMPLING_RATE = BoardShim.get_sampling_rate(BOARD_ID)  # Could be 100 Hz
            PPG_CHANNELS = BoardShim.get_eeg_channels(BOARD_ID)[:3]
            NUM_PPG_CH = len(PPG_CHANNELS)
            # ----- EDA/TEMP -----#
            ANC_SAMPLING_RATE = BoardShim.get_sampling_rate(BOARD_ID, BrainFlowPresets.AUXILIARY_PRESET)  # Could be 15 Hz
            ANC_CHANNELS = BoardShim.get_ppg_channels(BOARD_ID, BrainFlowPresets.AUXILIARY_PRESET)  # Temporary Data Stream
            NUM_ANC_CH = len(ANC_CHANNELS)
                                            
        # Initialization
        CHUNK_SIZE = 2
        POLLING_TIME = 1.0/AUX_SAMPLING_RATE  # How fast is the Process being polled (PPG:100 Hz)

        # MNE-LSL Initialization
        # ----- PPG -----#
        LSL_STREAM_NAME_1 = "EMOTIBIT_PPG"
        info_ppg = StreamInfo(LSL_STREAM_NAME_1, "PPG", NUM_PPG_CH, AUX_SAMPLING_RATE, "float32", "emotibit_ppg")
        ppg_names = ["PPG_Red", "PPG_IR", "PPG_Green"][:NUM_PPG_CH]
        info_ppg.set_channel_names(ppg_names)
        outlet_stream_1 = StreamOutlet(info_ppg)
        # ----- EDA/TEMP -----#
        LSL_STREAM_NAME_2 = "EMOTIBIT_ANC"
        info_anc = StreamInfo(LSL_STREAM_NAME_2, "Multi", NUM_ANC_CH, ANC_SAMPLING_RATE, "float32", "emotibit_anc")
        anc_names = ["EDA", "TEMP"] + [f"ANC_{channel_num}" for channel_num in range(3, NUM_ANC_CH + 1)]
        info_anc.set_channel_names(anc_names)
        outlet_stream_2 = StreamOutlet(info_anc)
        
        while True:
            try:
                cmd = cmd_queue.get_nowait()
                action = cmd.get("action")

                ### Device Commands ###
                if action == "OPEN_DEVICE":
                    
                    if not is_demo:
                        params = BrainFlowInputParams()
                        params.ip_address = "192.168.160.202"  # IP Address is Varying
                        params.ip_port = 3133
                        board = BoardShim(BOARD_ID, params)
                    else:
                        params = BrainFlowInputParams()
                        params.mac_address = "2"
                        board = BoardShim(BOARD_ID, params)

                    if not board.is_prepared():
                        board.prepare_session()
                        status_queue.put(StatusMpMsg(source=process_id,
                                                     message= "Emotibit device successfully opened",
                                                     state=action).model_dump())
                
                elif action == "CLOSE_DEVICE":
                    board.release_session()
                    is_streaming = False
                    status_queue.put(StatusMpMsg(source=process_id,
                                                 message= "Emotibit device successfully closed",
                                                 state=action).model_dump())
                
                elif action == "START_STREAM":
                    board.start_stream()
                    is_streaming = True
                    status_queue.put(StatusMpMsg(source=process_id,
                                                 message= "Emotibit device started streaming raw data",
                                                 state=action).model_dump())
                
                elif action == "STOP_STREAM":
                    board.stop_stream()
                    is_streaming = False
                    status_queue.put(StatusMpMsg(source=process_id,
                                                 message= "Emotibit device stopped streaming raw data",
                                                 state=action).model_dump())
                
                elif action == "START_RECORD":
                    now = datetime.now()
                    timestamp = now.strftime("%Y-%m-%d_%H-%M-%S")
                    filename = f"brainflow_raw_{timestamp}.csv"
                    board.start_stream(f"file://raw/{filename}:w")  # Saving to a file
                    is_streaming = True
                    status_queue.put(StatusMpMsg(source=process_id,
                                                 message=f"Emotibit device started streaming and recording raw data at {filename}",
                                                 state=action).model_dump())
                
                elif action == "STOP_RECORD":
                    board.stop_stream()
                    is_streaming = False
                    status_queue.put(StatusMpMsg(source=process_id, 
                                                 message=f"Emotibit device stopped streaming and saved raw data at {filename}",
                                                 state=action).model_dump())

                elif action == "EXIT":
                    break
                    
            except queue.Empty:
                pass

            except Exception as e:
                status_queue.put(StatusMpMsg(source=process_id, state="ERROR",
                                        message=str(e)).model_dump())

            # Data Ingestion and Streaming Modes
            if is_streaming:  # Mode
                if not is_demo:  # HW Data
                    # ----- PPG -----#
                    if board.get_board_data_count(preset=BrainFlowPresets.AUXILIARY_PRESET) >= CHUNK_SIZE:
                        data_1 = board.get_board_data(preset=BrainFlowPresets.AUXILIARY_PRESET)  # Get data from Brainflow hardware. With flushing (destructive read)
                        ppg_data = np.ascontiguousarray(data_1[PPG_CHANNELS].T.astype(np.float32, copy=False))
                        outlet_stream_1.push_chunk(ppg_data)  # Pushing Chunk Size Data to LSL Network
                     # ----- EDA/TEMP -----#
                    if board.get_board_data_count(preset=BrainFlowPresets.ANCILLARY_PRESET) >= CHUNK_SIZE:
                        data_2 = board.get_board_data(preset=BrainFlowPresets.ANCILLARY_PRESET)  # Get data from Brainflow hardware. With flushing (destructive read)
                        anc_data = np.ascontiguousarray(data_2[ANC_CHANNELS].T.astype(np.float32, copy=False))
                        outlet_stream_2.push_chunk(anc_data)  # Pushing Chunk Size Data to LSL Network
                else:  # Demo Data
                    if board.get_board_data_count(preset=BrainFlowPresets.DEFAULT_PRESET) >= CHUNK_SIZE:
                        data_1 = board.get_board_data(preset=BrainFlowPresets.DEFAULT_PRESET)  # Get data from Brainflow hardware. With flushing (destructive read)
                        ppg_data = np.ascontiguousarray(data_1[PPG_CHANNELS].T.astype(np.float32, copy=False))
                        outlet_stream_1.push_chunk(ppg_data)  # Pushing Chunk Size Data to LSL Network
                     # ----- EDA/TEMP -----#
                    if board.get_board_data_count(preset=BrainFlowPresets.AUXILIARY_PRESET) >= CHUNK_SIZE:
                        data_2 = board.get_board_data(preset=BrainFlowPresets.AUXILIARY_PRESET)  # Get data from Brainflow hardware. With flushing (destructive read)
                        anc_data = np.ascontiguousarray(data_2[ANC_CHANNELS].T.astype(np.float32, copy=False))
                        outlet_stream_2.push_chunk(anc_data)  # Pushing Chunk Size Data to LSL Network

            # Throttling to keep CPU usage low
            time.sleep(POLLING_TIME) 


    except Exception as e:
        status_queue.put(StatusMpMsg(source=process_id, state="ERROR",
                                   message=str(e)).model_dump())
    
    finally:
        del outlet_stream_1
        del outlet_stream_2
        if is_streaming:
            board.stop_stream()
        try:
            if board.is_prepared():
                board.release_session()
        except:
            pass
        status_queue.put(StatusMpMsg(source=process_id, state="EXIT",
                                   message="Exiting Process").model_dump())


def psychopy_process(status_queue: mp.Queue, experiment_module: str = "erp_core"):
    process_id = "PSYCHOPY"
    status_queue.put(StatusMpMsg(
        source=process_id,
        state="START",
        message="PsychoPy experiment started"
    ).model_dump())

    try:
        package_name = f"{__package__}.exps" if __package__ else "exps"
        experiment = importlib.import_module(f"{package_name}.{experiment_module}")

        experiment.main()
    except SystemExit:
        # PsychoPy uses core.quit(), which raises SystemExit on normal exit.
        pass
    except Exception as e:
        status_queue.put(StatusMpMsg(
            source=process_id,
            state="ERROR",
            message=str(e)
        ).model_dump())
    finally:
        status_queue.put(StatusMpMsg(
            source=process_id,
            state="EXIT",
            message="PsychoPy experiment finished"
        ).model_dump())
