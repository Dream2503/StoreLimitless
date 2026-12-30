import test from "node:test";
import assert from "node:assert/strict";

import {filePrefersNativePlayback, shouldUseMoviPlayback} from "../src/pages/dashboard/components/videoPlaybackRouting.js";

test("common browser video formats use the native media element before Movi", () => {
    for (const fileName of ["01.mp4", "movie.MP4", "clip.m4v", "movie.webm", "film.ogv", "film.ogg", "film.mov"]) {
        assert.equal(filePrefersNativePlayback(fileName), true, fileName);
        assert.equal(shouldUseMoviPlayback({fileName, streamUrl:"/public/stream/token"}), false, fileName);
    }
});

test("unknown formats retain Movi while MKV remains on its dedicated path", () => {
    for (const fileName of ["film.avi", "film.wmv", "film.flv", "no-extension"]) {
        assert.equal(shouldUseMoviPlayback({fileName, streamUrl:"/public/stream/token"}), true, fileName);
    }
    assert.equal(shouldUseMoviPlayback({
        fileName:"film.mkv", streamUrl:"/public/stream/token", isMatroska:true,
    }), false);
});

test("Movi is attempted once after native playback fails, then does not loop", () => {
    const common = {fileName:"01.mp4", streamUrl:"/public/stream/token"};
    assert.equal(shouldUseMoviPlayback({...common, moviFallbackFor:common.streamUrl}), true);
    assert.equal(shouldUseMoviPlayback({...common, moviFallbackFor:common.streamUrl, moviFailedFor:common.streamUrl}), false);
});

test("native Android, Media3 and Matroska paths never select Movi", () => {
    const common = {fileName:"01.mp4", streamUrl:"/public/stream/token", moviFallbackFor:"/public/stream/token"};
    assert.equal(shouldUseMoviPlayback({...common, isNativeMedia3:true}), false);
    assert.equal(shouldUseMoviPlayback({...common, isAndroidWebView:true}), false);
    assert.equal(shouldUseMoviPlayback({...common, isMatroska:true}), false);
    assert.equal(shouldUseMoviPlayback({...common, streamUrl:""}), false);
});
