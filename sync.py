import dxcam
import websocket
import json
import time
import threading
from collections import deque

#WebSocket endpoint used to receive telemetry from the server
WEBSOCKET_URL = "ws://127.0.0.1:8080/ws"
#Maximum permitted time difference between a screenshot and its matched telemetry data
MAX_MATCH_DIFFERENCE_MS = 10

perf_before = time.perf_counter()
wall_time = time.time()
perf_after = time.perf_counter()

Frame_Buffer_Duration_MS = 50

perf_midpoint = (perf_before + perf_after) / 2

WALL_CLOCK_OFFSET_SECONDS = wall_time - perf_midpoint

print(
    f"Clock calibration uncertainty: "
    f"{(perf_after - perf_before) * 500:.3f} ms"
)

frames = deque()
telemetry_samples = deque()
sample_available_perf_ns = {}

data_condition = threading.Condition()
stop_event = threading.Event()

last_sample_id = 0
synchronized_pairs = []

def telemetry_collector(ws):
    global last_sample_id

    print("[WebSocket] Telemetry collector started.")

    while not stop_event.is_set():

        try:
            message = ws.recv()
            available_at_ns = time.perf_counter_ns()

            if message is None:
                print("[WebSocket] Connection closed.")
                break

           

            data = json.loads(message)
            if data.get("type") != "telemetry":
                continue

            sample = data.get("sample")

            if not sample:
                continue

            with data_condition:
                    
                    sample_id = sample.get("sampleId")

                    if sample_id is None:
                        continue

                    if sample_id <= last_sample_id:
                        continue

                    telemetry_samples.append(sample)

                    sample_available_perf_ns[sample_id] = available_at_ns

                    last_sample_id = sample_id

                    data_condition.notify_all()

        except websocket.WebSocketTimeoutException:
            continue

        except websocket.WebSocketConnectionClosedException:
            if not stop_event.is_set():
                print("[WebSocket] Connection unexpectedly closed.")
            break

        except Exception as error:
            if not stop_event.is_set():
                print(f"[WebSocket] Receiver error: {error}")
            break

    print("[WebSocket] Telemetry collector stopped.")

def capture_frames():
    frame_id = 0
    last_frame_timestamp = None

    print("DXcam screenshot capture started.")

    camera = dxcam.create(
        output_color="BGRA",
        output_idx=0
    )

    try:
        #Start continuous screenshot capture
        camera.start(
            target_fps=0,
            video_mode=False
        )
        #Continuously retrieve latest avalable screenshot
        while not stop_event.is_set():

            result = camera.get_latest_frame(
                with_timestamp=True
            )

            if result is None:
                continue

            frame, frame_timestamp = result
            #Ignore frames that have already been processed
            if frame_timestamp == last_frame_timestamp:
                continue

            frame_present_perf_ns = int(
                frame_timestamp * 1_000_000_000
            )
            last_frame_timestamp = frame_timestamp

            frame_ready_perf_ns = time.perf_counter_ns()
           
            timestamp_ms = (
                frame_timestamp
                + WALL_CLOCK_OFFSET_SECONDS
            ) * 1000

            frame_id += 1

            with  data_condition:

                frames.append({

                    "frameId": frame_id,

                    "image": frame,

                    "timestampMs": timestamp_ms,

                    "capturePerfNs": frame_present_perf_ns,

                    "frameReadyPerfNs": frame_ready_perf_ns,
                })
                oldest_allowed_timestamp = (timestamp_ms - Frame_Buffer_Duration_MS)
                while( frames and frames[0]["timestampMs"] < oldest_allowed_timestamp):
                 frames.popleft()

                data_condition.notify_all()

    finally:

        camera.stop()
        camera.release()

    print("DXcam screenshot capture stopped.")



def match_samples():
    print("[Sync] Matching thread started.")

    while not stop_event.is_set():

        with data_condition:

            # Wait until both buffers contain data
            while (
                not stop_event.is_set()
                and (not telemetry_samples or not frames)
            ):
                data_condition.wait(timeout=0.005)

            if stop_event.is_set():
                break

            # Process the oldest telemetry sample first
            telemetry = telemetry_samples[0]

            telemetry_timestamp = telemetry["timestampMs"]

            # Find the earliest frame at or after the telemetry timestamp
            candidate = None

            for frame in frames:
                frame_timestamp = frame["timestampMs"]

                difference = frame_timestamp - telemetry_timestamp

                # Frames are stored chronologically.
                # Once a frame is too late, no later frame can match.
                if difference > MAX_MATCH_DIFFERENCE_MS:
                    break

                if difference >= 0:
                    candidate = frame
                    break

            # No eligible frame has arrived yet.
            if candidate is None:

                latest_frame_timestamp = frames[-1]["timestampMs"]

                # If the newest frame is still within the permitted
                # window, wait for another screenshot.
                if latest_frame_timestamp < (
                    telemetry_timestamp + MAX_MATCH_DIFFERENCE_MS
                ):
                    data_condition.wait(timeout=0.005)
                    continue

                # The matching window has passed.
                # Discard this telemetry sample.
                telemetry_samples.popleft()
                print("[Sync] No matching frame found.")
                continue

            # Calculate the difference between the two timestamps
            difference = (
                candidate["timestampMs"] - telemetry_timestamp
            )

            # Create the synchronized pair
            pair = {
                "sampleId": telemetry["sampleId"],
                "telemetry": telemetry,
                "frame": candidate,
                "frameDifferenceMs": difference,
                "pairReadyPerfNs": time.perf_counter_ns()
            }

            # Remove both items so neither is reused
            telemetry_samples.popleft()
            while frames and frame[0] is not candidate:
                frames.popleft()

            frames.popleft()

            synchronized_pairs.append(pair)

            print(
                f"[Sync] Pair ready | "
                f"Sample: {pair['sampleId']} | "
                f"Frame difference: {difference:.3f} ms"
            )

    print("[Sync] Matching thread stopped.")

def main():
    matcher_thread = None

    global last_sample_id

    ws = None
    collector_thread = None

    try:

        print("[WebSocket] Connecting...")

        ws = websocket.create_connection(
            WEBSOCKET_URL,
            timeout=5
        )

        handshake = json.loads(ws.recv())

        if handshake.get("type") != "connected":
            raise RuntimeError("Invalid WebSocket handshake.")

        # Ignore samples collected before this test
        last_sample_id = handshake.get("latestSampleId", 0)

        print("[WebSocket] Connected successfully.")

        print(
            f"[WebSocket] Starting after sample ID: "
            f"{last_sample_id}"
        )

        ws.settimeout(0.5)

        # Start WebSocket receiver
        collector_thread = threading.Thread(
            target=telemetry_collector,
            args=(ws,),
            daemon=True
        )

        collector_thread.start()

        matcher_thread = threading.Thread(
          target=match_samples,
           daemon=True
        )

        matcher_thread.start()

        capture_frames()

    except Exception as error:

        print(f"Test error: {error}")
       
    finally:

        stop_event.set()

        with data_condition:
            data_condition.notify_all()

        if ws is not None:
            ws.close()

        if collector_thread is not None:
            collector_thread.join(timeout=2)
        if matcher_thread is not None:
            matcher_thread.join(timeout=2)

#Only execute the test when this file is run directly
if __name__ == "__main__":
    main()