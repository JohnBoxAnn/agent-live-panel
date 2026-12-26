"""Compare incremental, top-down DIB writes with full Pillow frames, without a window."""
from __future__ import annotations

import ctypes
import os
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_live_panel import win_overlay as overlay
from agent_live_panel.render import MotionCard, PanelMessage, PanelView, render_controls, render_panel
from agent_live_panel.win_overlay import rgba_to_premultiplied_bgra


def frame(box=None, color=(209, 97, 43, 175)):
    # Nonzero RGB under zero alpha must never make an empty row dirty.
    img = Image.new("RGBA", (37, 23), (70, 20, 190, 0))
    if box:
        img.paste(color, box)
    return img


class DirtyRegionTests(unittest.TestCase):
    def check_frames(self, *frames):
        width, height = size = frames[0].size
        total = width * height * 4
        storage = ctypes.create_string_buffer(total + 32)
        ctypes.memset(storage, 0xA5, ctypes.sizeof(storage))
        bits = ctypes.c_void_p(ctypes.addressof(storage) + 16)
        previous = (0, 0, width, height)
        counts = []
        for index, img in enumerate(frames):
            previous, rows = overlay._write_dib_rows(bits, size, img, previous)
            counts.append(rows)
            self.assertEqual(ctypes.string_at(bits, total), rgba_to_premultiplied_bgra(img), f"frame {index}")
            self.assertEqual(storage[:16] + storage[-16:], b"\xa5" * 32)
        return counts

    def test_first_empty_clear_repeat_and_restore(self):
        empty = frame()
        card = frame((4, 7, 22, 13))
        self.assertEqual(self.check_frames(empty, empty, card, empty, empty, card), [23, 0, 6, 6, 0, 6])

    def test_move_shrink_and_recolor_same_bounds(self):
        start = frame((1, 2, 21, 14))
        moved = frame((17, 16, 36, 20))
        small = frame((19, 17, 24, 18))
        changed = frame((19, 17, 24, 18), (5, 255, 62, 43))
        self.assertEqual(self.check_frames(start, moved, small, changed, frame()), [23, 18, 4, 1, 1])

    def test_top_bottom_and_single_corner_pixels(self):
        last = frame((36, 22, 37, 23), (255, 0, 250, 1))
        first = frame((0, 0, 1, 1))
        bottom = frame((0, 22, 1, 23))
        self.assertEqual(self.check_frames(frame(), last, frame(), first, bottom, frame()), [23, 1, 1, 1, 23, 1])

    def test_overlapping_layers_and_all_alpha_levels(self):
        gradient = Image.new("RGBA", (256, 5), (237, 42, 131, 0))
        gradient.putalpha(Image.frombytes("L", gradient.size, bytes(range(256)) * 5))
        empty = Image.new("RGBA", (269, 21))
        first = empty.copy()
        first.alpha_composite(gradient, (3, 5))
        layered = first.copy()
        layered.alpha_composite(Image.new("RGBA", (151, 7), (59, 99, 247, 109)), (79, 7))
        layered.alpha_composite(gradient, (9, 8))
        self.assertEqual(self.check_frames(empty, first, layered, first, empty), [21, 5, 9, 9, 5])

    def test_full_width_and_opposite_edges_fall_back(self):
        wide = frame((0, 6, 37, 8))
        left, right = frame((0, 3, 2, 4)), frame((35, 3, 37, 4))
        self.assertEqual(self.check_frames(frame(), wide, left, right, right), [23, 23, 23, 23, 1])

    def test_invalid_or_failed_bbox_and_next_clear(self):
        card = frame((2, 12, 9, 18))
        for bad in ((1, -1, 3, 4), (2, 3, 9, 24), (7, 9, 7, 11), (1, 2, 3), (1, 1.5, 4, 5), OSError()):
            with self.subTest(bad=bad), patch.object(card, "getbbox", side_effect=[bad]):
                self.assertEqual(self.check_frames(frame(), card, frame(), frame()), [23, 23, 23, 0])

    def test_non_rgba_frames(self):
        black = Image.new("RGB", (37, 23))
        gray = frame((3, 4, 10, 7)).convert("LA")
        self.assertEqual(self.check_frames(frame(), black, gray, frame()), [23, 23, 23, 3])

    def test_size_and_byte_count_checked_before_copy(self):
        img = frame((1, 3, 5, 9))
        storage = ctypes.create_string_buffer(img.width * img.height * 4)
        bits = ctypes.cast(storage, ctypes.c_void_p)
        with self.assertRaises(RuntimeError):
            overlay._write_dib_rows(bits, img.size[::-1], img, None)
        with patch.object(overlay, "rgba_to_premultiplied_bgra", return_value=b"short"):
            with self.assertRaises(RuntimeError):
                overlay._write_dib_rows(bits, img.size, img, None)
        self.assertEqual(storage.raw, bytes(len(storage)))

    @unittest.skipUnless(os.name == "nt", "panel uses Windows fonts")
    def test_rendered_cards_collapse_fade_dock_and_restore(self):
        text = "Two lines of text on a concise card. " * 3
        messages = tuple(PanelMessage(str(i), i, "test", "agent.activity", "Test", text, (text,),
                                      1000, 3000, "activity") for i in range(3))
        view = PanelView("", 3, mode="concise", messages=messages)
        cards = tuple(MotionCard(m, opacity=0.6, collapse=0.5, phase="exiting") for m in messages)
        views = (view, replace(view, body_opacity=0.4), replace(view, motion_cards=cards),
                 replace(view, collapsed=True), replace(view, docked_edge="right"), view)
        frames = [render_panel(v, width=1080, height=640) for v in views]
        rows = self.check_frames(*frames)
        self.assertEqual(rows[0], 640)
        self.assertTrue(0 < rows[3] < rows[1] < 640)
        self.assertEqual(rows[4:], [0, rows[1]])

    @unittest.skipUnless(os.name == "nt", "Windows layered overlay")
    def test_control_blit_submits_full_window_even_on_empty_frames(self):
        view = PanelView("", 0)
        idle, menu = render_controls(view), render_controls(replace(view, menu_open=True))
        width, height = idle.size
        host = overlay.LayeredOverlay(None, width=width, height=height, renderer=render_controls)
        total = width * height * 4
        storage = ctypes.create_string_buffer(total)
        ctypes.memset(storage, 0xA5, total)
        host._bits = ctypes.cast(storage, ctypes.c_void_p)
        empty = Image.new("RGBA", idle.size)
        frames = (idle, menu, idle, idle, empty, empty, idle)
        idle_box = idle.getchannel("A").getbbox()
        union_box = Image.alpha_composite(idle, menu).getchannel("A").getbbox()
        idle_height = idle_box[3] - idle_box[1]
        menu_height = union_box[3] - union_box[1]
        with (
            patch.object(overlay, "_user32") as user32,
            patch.object(overlay, "rgba_to_premultiplied_bgra", wraps=rgba_to_premultiplied_bgra) as convert,
        ):
            user32.GetSystemMetrics.return_value = 1080
            user32.UpdateLayeredWindow.return_value = True
            counts = []
            for img in frames:
                host._blit(img)
                self.assertEqual(storage.raw, rgba_to_premultiplied_bgra(img))
                rows = host.info["blit_rows"]
                counts.append(rows)
                self.assertEqual(host.info["blit_bytes"], rows * width * 4)
                size_arg = user32.UpdateLayeredWindow.call_args.args[3]
                size = ctypes.cast(size_arg, ctypes.POINTER(overlay._SIZE)).contents
                self.assertEqual((size.cx, size.cy), idle.size)
            self.assertEqual(counts, [height, menu_height, menu_height, idle_height, idle_height, 0, idle_height])
            self.assertEqual([call.args[0].size for call in convert.call_args_list],
                             [(width, rows) for rows in counts if rows])
            self.assertEqual(user32.UpdateLayeredWindow.call_count, len(frames))
            self.assertEqual(host.info["renders"], len(frames))
            self.assertEqual(host.info["full_blits"], 1)


if __name__ == "__main__":
    unittest.main()
