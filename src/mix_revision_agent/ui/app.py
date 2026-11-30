"""Mix Revision Agent — Streamlit UI (revised MVP).

A local desktop application that:
1. Lets the user upload an Ableton Live Set (.als) file first.
2. Extracts all track names from the .als session file.
3. Asks whether the revision is for the whole track or a segment.
4. Displays controls to construct volume edit request(s).
5. Applies the track-volume change to the .als file synchronously.
6. Provides a download button for the modified .als file.

Run with: streamlit run src/mix_revision_agent/ui/app.py
"""

from __future__ import annotations

import logging
import os
import random
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))

from mix_revision_agent.ableton.session import (
    apply_volume_edits,
    calculate_song_length,
    clamp_db,
    db_to_linear,
    find_volume_automation_target_id,
    get_manual_volume_value,
    insert_automation_envelope,
    linear_to_db,
    load_session,
    SessionError,
    TrackNotFoundError,
    AmbiguousTrackError,
)

logger = logging.getLogger(__name__)


@dataclass
class RevisionResult:
    success: bool
    output_path: Optional[Path] = None
    track_name: Optional[str] = None
    old_db: Optional[float] = None
    new_db: Optional[float] = None
    error: Optional[str] = None
    xml_excerpt: Optional[str] = None  # For segment revision FloatEvent XML
    pointee_id: Optional[str] = None  # For segment revision PointeeId lookup


def extract_track_names(als_path: Path) -> list[str]:
    root = load_session(als_path)
    names: set[str] = set()
    for track in root.findall(".//Tracks/*"):
        name_el = track.find("Name")
        if name_el is None:
            continue
        user_name_el = name_el.find("UserName")
        if user_name_el is not None:
            value = user_name_el.get("Value", "")
            if value:
                names.add(value)
                continue
        effective_name_el = name_el.find("EffectiveName")
        if effective_name_el is not None:
            value = effective_name_el.get("Value", "")
            if value:
                names.add(value)
    return sorted(names)


def mmss_to_beats(timestamp_mmss: str, bpm: float = 120.0) -> float:
    """Convert an MM:SS timestamp to Ableton musical beats (default 120 BPM)."""
    parts = timestamp_mmss.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid timestamp format '{timestamp_mmss}': expected MM:SS")
    try:
        minutes = int(parts[0])
        seconds = int(parts[1])
    except ValueError:
        raise ValueError(f"Invalid timestamp format '{timestamp_mmss}': expected MM:SS")
    if minutes < 0 or seconds < 0 or seconds >= 60:
        raise ValueError(f"Invalid timestamp '{timestamp_mmss}': seconds must be 0-59")
    total_seconds = minutes * 60 + seconds
    return total_seconds * (bpm / 60.0)


def seconds_to_mmss(total_seconds: float) -> str:
    """Convert total seconds to MM:SS string."""
    minutes = int(total_seconds // 60)
    seconds = int(total_seconds % 60)
    return f"{minutes:02d}:{seconds:02d}"


st.set_page_config(page_title="Mix Revision Agent", page_icon="🎛️", layout="centered")
st.title("🎛️ Mix Revision Agent")

if "track_names" not in st.session_state:
    st.session_state.track_names = []
if "als_tmp_path" not in st.session_state:
    st.session_state.als_tmp_path = None
if "last_result" not in st.session_state:
    st.session_state.last_result = None
if "revisions" not in st.session_state:
    st.session_state.revisions = []  # whole-track revisions
if "revision_type" not in st.session_state:
    st.session_state.revision_type = None  # "whole track" or "segment of a track"
if "segment_revisions" not in st.session_state:
    st.session_state.segment_revisions = []  # segment revisions
if "show_add_type_selector" not in st.session_state:
    st.session_state.show_add_type_selector = False
if "used_float_ids" not in st.session_state:
    st.session_state.used_float_ids = set()
if "final_output_path" not in st.session_state:
    st.session_state.final_output_path = None
if "song_length" not in st.session_state:
    st.session_state.song_length = None
if "song_total_seconds" not in st.session_state:
    st.session_state.song_total_seconds = None


# ---------------------------------------------------------------------------
# Step 1: Upload .als file
# ---------------------------------------------------------------------------

st.subheader("1. Upload .als file")
uploaded_file = st.file_uploader(
    "Choose an Ableton Live Set (.als) file",
    type=["als"],
    help="Select the .als file to modify. The original file is never overwritten.",
)

if uploaded_file is not None:
    tmp_dir = tempfile.mkdtemp(prefix="mix_revision_")
    tmp_als_path = os.path.join(tmp_dir, uploaded_file.name)
    with open(tmp_als_path, "wb") as f:
        f.write(uploaded_file.getbuffer())

    if st.session_state.als_tmp_path != tmp_als_path:
        st.session_state.als_tmp_path = tmp_als_path
        st.session_state.last_result = None
        st.session_state.revisions = []
        st.session_state.segment_revisions = []
        st.session_state.revision_type = None
        st.session_state.show_add_type_selector = False
        st.session_state.used_float_ids = set()
        st.session_state.final_output_path = None
        st.session_state.song_length = None
        st.session_state.song_total_seconds = None
        try:
            track_names = extract_track_names(Path(tmp_als_path))
            st.session_state.track_names = track_names

            # Calculate song length for default ending timestamp
            song_length = calculate_song_length(Path(tmp_als_path))
            st.session_state.song_length = song_length
            if song_length:
                st.session_state.song_total_seconds = song_length["total_seconds"]
            else:
                st.session_state.song_total_seconds = None
        except Exception as exc:
            st.error(f"Failed to read .als file: {exc}")
            st.session_state.track_names = []


# ---------------------------------------------------------------------------
# Step 2: Revision type question
# ---------------------------------------------------------------------------

if st.session_state.track_names:
    st.subheader("2. Is your revision for the entire track or a segment of a track?")

    revision_type_options = ["Select...", "whole track", "segment of a track"]

    default_index = 0
    if st.session_state.revision_type in ("whole track", "segment of a track"):
        default_index = revision_type_options.index(st.session_state.revision_type)

    revision_type = st.selectbox(
        "Revision type",
        options=revision_type_options,
        index=default_index,
        key="revision_type_selector",
    )

    if revision_type != st.session_state.revision_type:
        st.session_state.revision_type = revision_type
        st.session_state.revisions = []
        st.session_state.segment_revisions = []
        st.session_state.show_add_type_selector = False
        st.session_state.used_float_ids = set()
        st.session_state.final_output_path = None
        st.session_state.song_length = None
        st.session_state.song_total_seconds = None

        # Auto-create Revision 1 when a type is first selected
        if revision_type == "whole track" and st.session_state.track_names:
            st.session_state.revisions.append(
                {
                    "track": st.session_state.track_names[0],
                    "property": "volume",
                    "direction": "increase",
                    "value": 1.0,
                }
            )
        elif revision_type == "segment of a track" and st.session_state.track_names:
            st.session_state.segment_revisions.append(
                {
                    "track": st.session_state.track_names[0],
                    "direction": "increase",
                    "timestamp": "00:00",
                    "value": 1.0,
                }
            )

    # ---------------------------------------------------------------------------
    # Step 3: Whole track revisions OR Segment Revision section
    # ---------------------------------------------------------------------------

    if st.session_state.revision_type == "whole track":
        st.subheader("3. Build your revision request(s)")

        # Render each revision request
        for idx in range(len(st.session_state.revisions)):
            rev = st.session_state.revisions[idx]
            st.markdown(f"### Revision {idx + 1}")

            # Individual revision inputs
            col_trk, col_prop, col_dir, col_val = st.columns(4)

            with col_trk:
                track_name = st.selectbox(
                    "Track",
                    options=st.session_state.track_names,
                    index=st.session_state.track_names.index(rev["track"])
                    if rev["track"] in st.session_state.track_names
                    else 0,
                    key=f"rev_{idx}_track",
                )

            with col_prop:
                property_name = st.selectbox(
                    "Property",
                    options=["volume"],
                    index=0,
                    key=f"rev_{idx}_property",
                )

            with col_dir:
                property_direction = st.selectbox(
                    "Direction",
                    options=["increase", "decrease"],
                    index=0 if rev["direction"] == "increase" else 1,
                    key=f"rev_{idx}_direction",
                )

            with col_val:
                property_values = [
                    round(1.0 + i * 0.1, 1)
                    for i in range(int((6.0 - 1.0) / 0.1) + 1)
                ]
                value_index = (
                    property_values.index(rev["value"])
                    if rev["value"] in property_values
                    else 0
                )
                property_value = st.selectbox(
                    "Value (dB)",
                    options=property_values,
                    index=value_index,
                    key=f"rev_{idx}_value",
                )

            # Update session state with current widget values
            rev["track"] = track_name
            rev["property"] = property_name
            rev["direction"] = property_direction
            rev["value"] = property_value

            # Build colored sentence for this revision
            direction_color = (
                "#ff7f0e" if rev["direction"] == "increase" else "#2ca02c"
            )
            property_color = (
                "#2ca02c" if rev["property"] == "volume" else "#ffffff"
            )
            track_color = "#1f77b4"
            value_color = "#d62728"
            direction_word = rev["direction"].capitalize()

            sentence_html = (
                '<div style="font-size: 20px; line-height: 1.6; margin: 8px 0; '
                'padding: 8px; background: rgba(255,255,255,0.05); border-radius: 6px;">'
                f'<span style="color: #ffffff;">I want to modify the </span>'
                f'<span style="color: {track_color}; font-weight: bold;">{rev["track"]}</span>'
                f'<span style="color: #ffffff;"> track. The </span>'
                f'<span style="color: {property_color}; font-weight: bold;">{rev["property"]}</span>'
                f'<span style="color: #ffffff;"> should </span>'
                f'<span style="color: {direction_color}; font-weight: bold;">{direction_word}</span>'
                f'<span style="color: #ffffff;"> by </span>'
                f'<span style="color: {value_color}; font-weight: bold;">{rev["value"]}</span>'
                f'<span style="color: #ffffff;"> dB.</span>'
                "</div>"
            )
            st.markdown(sentence_html, unsafe_allow_html=True)
            st.divider()

    elif st.session_state.revision_type == "segment of a track":
        st.subheader("Segment Revision")

        # Render each segment revision request
        for idx in range(len(st.session_state.segment_revisions)):
            seg = st.session_state.segment_revisions[idx]
            st.markdown(f"### Segment Revision {idx + 1}")

            col_trk, col_dir, col_start_ts, col_end_ts, col_val = st.columns(5)

            with col_trk:
                seg_track = st.selectbox(
                    "Track",
                    options=st.session_state.track_names,
                    index=st.session_state.track_names.index(seg["track"])
                    if seg["track"] in st.session_state.track_names
                    else 0,
                    key=f"seg_{idx}_track",
                )

            with col_dir:
                seg_direction = st.selectbox(
                    "Direction",
                    options=["increase", "decrease"],
                    index=0 if seg["direction"] == "increase" else 1,
                    key=f"seg_{idx}_direction",
                )

            with col_start_ts:
                seg_timestamp = st.text_input(
                    "Starting Timestamp (MM:SS)",
                    value=seg.get("timestamp", "00:00"),
                    key=f"seg_{idx}_timestamp",
                    help="Enter starting timestamp in MM:SS format (00:00 - 05:00)",
                )

            with col_end_ts:
                default_end = (
                    seconds_to_mmss(st.session_state.song_total_seconds)
                    if st.session_state.song_total_seconds
                    else "03:00"
                )
                seg_timestamp_end = st.text_input(
                    "Ending Timestamp (MM:SS)",
                    value=seg.get("timestamp_end", default_end),
                    key=f"seg_{idx}_timestamp_end",
                    help="Enter ending timestamp in MM:SS format (00:00 - 05:00)",
                )

            with col_val:
                seg_value_options = [
                    round(1.0 + i * 0.1, 1)
                    for i in range(int((6.0 - 1.0) / 0.1) + 1)
                ]
                seg_value_index = (
                    seg_value_options.index(seg.get("value", 1.0))
                    if seg.get("value", 1.0) in seg_value_options
                    else 0
                )
                seg_value = st.selectbox(
                    "Value (dB)",
                    options=seg_value_options,
                    index=seg_value_index,
                    key=f"seg_{idx}_value",
                )

            # Update session state
            seg["track"] = seg_track
            seg["direction"] = seg_direction
            seg["timestamp"] = seg_timestamp
            seg["timestamp_end"] = seg_timestamp_end
            seg["value"] = seg_value

            st.divider()

    # ---------------------------------------------------------------------------
    # Add / Remove Revision buttons (appear for both types)
    # ---------------------------------------------------------------------------

    if st.session_state.revision_type in ("whole track", "segment of a track"):

        if st.button("+ Add Revision", key="add_revision"):
            st.session_state.show_add_type_selector = True
            st.rerun()

        if st.session_state.show_add_type_selector:
            add_type = st.selectbox(
                "Select revision type",
                options=["whole track", "segment of a track"],
                key="add_revision_type_selector",
            )
            col_add, col_cancel = st.columns(2)
            with col_add:
                if st.button("Add this revision", key="confirm_add_revision"):
                    if add_type == "whole track":
                        st.session_state.revisions.append(
                            {
                                "track": (
                                    st.session_state.track_names[0]
                                    if st.session_state.track_names
                                    else ""
                                ),
                                "property": "volume",
                                "direction": "increase",
                                "value": 1.0,
                            }
                        )
                    else:
                        st.session_state.segment_revisions.append(
                            {
                                "track": (
                                    st.session_state.track_names[0]
                                    if st.session_state.track_names
                                    else ""
                                ),
                                "direction": "increase",
                                "timestamp": "00:00",
                                "timestamp_end": "03:00",
                                "value": 1.0,
                            }
                        )
                    st.session_state.show_add_type_selector = False
                    st.rerun()
            with col_cancel:
                if st.button("Cancel", key="cancel_add_revision"):
                    st.session_state.show_add_type_selector = False
                    st.rerun()

        # Remove Last Revision button
        total_revisions = len(st.session_state.revisions) + len(
            st.session_state.segment_revisions
        )
        if total_revisions > 1:
            if st.button("− Remove Last Revision", key="remove_revision"):
                if (
                    st.session_state.revision_type == "whole track"
                    and st.session_state.revisions
                ):
                    st.session_state.revisions.pop()
                elif (
                    st.session_state.revision_type == "segment of a track"
                    and st.session_state.segment_revisions
                ):
                    st.session_state.segment_revisions.pop()
                st.rerun()

    # ---------------------------------------------------------------------------
    # Step 4: Apply all revisions
    # ---------------------------------------------------------------------------

    # Compute all edits for processing
    edits = []
    for idx in range(len(st.session_state.revisions)):
        rev = st.session_state.revisions[idx]
        delta = rev["value"] if rev["direction"] == "increase" else -rev["value"]
        edits.append((rev["track"], clamp_db(delta)))

    has_whole_track = len(edits) > 0
    has_segment = len(st.session_state.segment_revisions) > 0

    st.subheader("4. Apply all revisions")
    process_clicked = st.button(
        "Apply All Revisions",
        type="primary",
        disabled=not (has_whole_track or has_segment),
    )

    if process_clicked:
        # Print requested changes to console
        print(f"\n{'='*60}")
        print("REVISION REQUESTS TO APPLY:")
        print(f"{'='*60}")
        for idx, (track, delta) in enumerate(edits, 1):
            rev = st.session_state.revisions[idx - 1]
            direction_word = rev["direction"].capitalize()
            print(
                f"  {idx}. Track: {track}, {direction_word} {rev['value']} dB (delta: {delta:+.2f})"
            )
        for idx, seg in enumerate(st.session_state.segment_revisions, len(edits) + 1):
            print(
                f"  {idx}. Track: {seg['track']}, {seg['direction']} at {seg['timestamp']} ({seg['value']} dB)"
            )
        print(f"{'='*60}\n")

        als_path = st.session_state.als_tmp_path
        if not als_path:
            st.error("No .als file loaded. Please upload a file first.")
        elif not edits and not st.session_state.segment_revisions:
            st.error("No revisions defined. Add at least one revision.")
        else:
            results = []
            current_path = Path(als_path)

            # Step A: Apply whole-track volume edits (if any)
            if edits:
                try:
                    plans = apply_volume_edits(
                        baseline_path=current_path,
                        edits=edits,
                    )
                    current_path = plans[0].output_path
                    for plan in plans:
                        old_db = linear_to_db(plan.old_linear_gain)
                        new_db = plan.volume_db_target
                        results.append(
                            RevisionResult(
                                success=True,
                                output_path=plan.output_path,
                                track_name=plan.track_name,
                                old_db=old_db,
                                new_db=new_db,
                            )
                        )
                except (
                    SessionError,
                    TrackNotFoundError,
                    AmbiguousTrackError,
                    ValueError,
                ) as exc:
                    logger.exception("Whole-track revision processing failed")
                    st.session_state.last_result = None
                    st.error(f"Revision processing failed: {exc}")

            # Step B: Process segment revisions (insert AutomationEnvelope into .als file)
            for seg in st.session_state.segment_revisions:
                try:
                    starting_beats = mmss_to_beats(seg["timestamp"])
                    ending_beats = mmss_to_beats(seg.get("timestamp_end", "00:00"))

                    # Validate ending timestamp >= starting timestamp
                    if ending_beats < starting_beats:
                        st.error(
                            f"Segment revision for {seg['track']}: Ending timestamp "
                            f"({seg.get('timestamp_end', '00:00')}) must be >= "
                            f"starting timestamp ({seg['timestamp']})."
                        )
                        continue

                    starting_time_beats = int(round(starting_beats))
                    int_beats = int(round(ending_beats))

                    delta = (
                        seg["value"] if seg["direction"] == "increase" else -seg["value"]
                    )
                    target_db = clamp_db(delta)
                    target_linear = db_to_linear(target_db)

                    # Look up current manual volume value for the track
                    current_manual_value = get_manual_volume_value(
                        current_path, seg["track"]
                    )
                    if current_manual_value is None:
                        current_manual_value = "1"

                    # Generate unique Ids for all three FloatEvents
                    float_ids = []
                    for _ in range(3):
                        while True:
                            fid = random.randint(1, 10_000_000)
                            if fid not in st.session_state.used_float_ids:
                                st.session_state.used_float_ids.add(fid)
                                float_ids.append(fid)
                                break

                    # Generate a unique Id for the AutomationEnvelope
                    while True:
                        envelope_id = random.randint(1, 10_000_000)
                        if envelope_id not in st.session_state.used_float_ids:
                            st.session_state.used_float_ids.add(envelope_id)
                            break

                    # Look up PointeeId for this track
                    pointee_id = find_volume_automation_target_id(
                        current_path, seg["track"]
                    )
                    if pointee_id is None:
                        pointee_id_display = "N/A"
                    else:
                        pointee_id_display = pointee_id

                    # Build XML excerpt with AutomationEnvelope > EnvelopeTarget > Automation > Events > FloatEvents
                    xml_excerpt = (
                        f'<AutomationEnvelope Id="{envelope_id}">\n'
                        f'    <EnvelopeTarget>\n'
                        f'        <PointeeId Value="{pointee_id_display}" />\n'
                        f'    </EnvelopeTarget>\n'
                        f'    <Automation>\n'
                        f'        <Events>\n'
                        f'            <FloatEvent Id="{float_ids[0]}" Time="-63072000" Value="{current_manual_value}" />\n'
                        f'            <FloatEvent Id="{float_ids[1]}" Time="{starting_time_beats}" Value="{current_manual_value}" />\n'
                        f'            <FloatEvent Id="{float_ids[2]}" Time="{int_beats}" Value="{target_linear:.8f}" />\n'
                        f'        </Events>\n'
                        f'    </Automation>\n'
                        f'</AutomationEnvelope>'
                    )

                    # Insert the envelope into the .als file
                    current_path = insert_automation_envelope(
                        current_path, seg["track"], xml_excerpt
                    )

                    results.append(
                        RevisionResult(
                            success=True,
                            output_path=current_path,
                            track_name=seg["track"],
                            old_db=None,
                            new_db=None,
                            xml_excerpt=xml_excerpt,
                            pointee_id=pointee_id,
                        )
                    )
                except (SessionError, ValueError) as exc:
                    st.error(f"Segment revision failed for {seg['track']}: {exc}")

            st.session_state.last_result = results
            st.session_state.final_output_path = current_path

            # Calculate and store song length
            song_length = calculate_song_length(current_path)
            st.session_state.song_length = song_length
            if song_length is None:
                st.error(
                    "Could not calculate song length from the .als file. "
                    "Default Ending Timestamp will be 03:00."
                )


# ---------------------------------------------------------------------------
# Display results
# ---------------------------------------------------------------------------

if st.session_state.last_result:
    results = st.session_state.last_result
    if isinstance(results, list):
        st.subheader("Results")

        all_success = all(r.success for r in results)
        if all_success:
            st.success(f"✅ Applied {len(results)} revision(s).")
            for r in results:
                if r.xml_excerpt:
                    st.code(r.xml_excerpt, language="xml")
                    if r.pointee_id:
                        st.write(f"PointeeId={r.pointee_id}")
                    else:
                        st.write(f"PointeeId not found for {r.track_name}.")
                else:
                    st.write(
                        f"• {r.track_name}: {r.old_db:.2f} dB → {r.new_db:.2f} dB"
                    )
        else:
            st.error("Some revisions failed:")
            for r in results:
                if r.success:
                    if r.xml_excerpt:
                        st.code(r.xml_excerpt, language="xml")
                        if r.pointee_id:
                            st.write(f"PointeeId={r.pointee_id}")
                        else:
                            st.write(f"PointeeId not found for {r.track_name}.")
                    else:
                        st.success(
                            f"✅ {r.track_name}: {r.old_db:.2f} dB → {r.new_db:.2f} dB."
                        )
                else:
                    st.error(f"❌ {r.track_name}: {r.error}")

        # Display song length
        song_length = st.session_state.song_length
        if song_length:
            st.divider()
            st.write(f"**Total Beats:** {song_length['max_beats']}")
            st.write(f"**BPM:** {song_length['bpm']}")
            st.write(f"**Duration:** {song_length['duration_str']}")

        # Download button for the final output file
        if st.session_state.final_output_path and st.session_state.final_output_path.exists():
            output_path = st.session_state.final_output_path
            with open(output_path, "rb") as f:
                file_bytes = f.read()
            output_name = output_path.name
            st.download_button(
                label="⬇️ Download modified .als file",
                data=file_bytes,
                file_name=output_name,
                mime="application/octet-stream",
                type="primary",
            )
            st.info(
                "The original .als file is unchanged.\n"
                "The modified file is a new versioned file with all revisions applied."
            )

        if st.button("Start over"):
            st.session_state.last_result = None
            st.session_state.track_names = []
            st.session_state.als_tmp_path = None
            st.session_state.revisions = []
            st.session_state.segment_revisions = []
            st.session_state.revision_type = None
            st.session_state.show_add_type_selector = False
            st.session_state.used_float_ids = set()
            st.session_state.final_output_path = None
            st.session_state.song_length = None
            st.session_state.song_total_seconds = None
            st.rerun()

st.divider()
st.markdown(
    "**Safety notes:**\n"
    "- Original .als files are never overwritten.\n"
    "- Volume changes are clamped to the safe range [-70 dB, +6.02 dB].\n"
    "- All processing happens locally — no files are uploaded to external services."
)
