class MicroSnapshot {
    @org.junit.Test fun fragments() {
        response.text shouldContain "alpha"
        assertThat(response.text).doesNotContain("beta")
        assertTrue(response.text.contains("""gamma"""))
        response.text shouldContain "$dynamic"
    }

    @org.junit.Test fun whole() {
        out shouldContain "alpha"
        out shouldContain "beta"
        out shouldContain "gamma"
        out shouldBe expected
    }
    @org.junit.Test fun userAgents() {
        val acceptable = setOf("Chromium Android", "Chromium Tablet")
        assertTrue(acceptable.contains("Chromium Android"))
        assertTrue(acceptable.contains("Chromium Tablet"))
        assertFalse(acceptable.contains("Safari iOS"))
    }

    @org.junit.Test fun commandArguments() {
        val plan = planVideo()
        assertTrue(plan.ffmpegArgs.contains("tonemap="))
        assertTrue(plan.ffmpegArgs.contains("-colorspace bt709"))
        assertTrue(plan.ffmpegArgs.contains("-movflags +faststart"))
    }
}
