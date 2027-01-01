package main

import (
	"fmt"
	"net/http"
	"time"
)

// ################################################################################################################
// ##                                                                                                            ##
// ##   UPDATE RATES: how often each kind of thing is refreshed, in SECONDS.                                     ##
// ##                                                                                                            ##
// ##   GAME LAGGY? Make the numbers under "BUILDINGS" bigger, pipesS and beltsS first, then restart the         ##
// ##   monitor (or push this file and let it deploy) and reload the page. Nothing else needs changing.          ##
// ##                                                                                                            ##
// ##   Smaller = more up to date, but more work for the game. 0.25 is the fastest. Something the game can't     ##
// ##   answer that quickly just comes as fast as it can. Nothing is asked for while no page is showing it.      ##
// ##                                                                                                            ##
// ################################################################################################################

const (
	// ---- BUILDINGS ----------------------------------------------------------------------------------------------

	beltsS      = 1 // conveyor belts, lifts, splitters, mergers. THE BIGGEST LIST (12 MB with 6,000 belts)  (upstream: 60)
	pipesS      = 1 // pipes, junctions, pumps, valves. Big, and THE GAME WAITS while it's put together      (upstream: 60)
	powerNetS   = 1 // power lines, poles, outlets, towers, switches: the power network on the map           (upstream: 30)
	machinesS   = 1 // machines, miners, extractors, generators, and what uses power                         (upstream: 5)
	storageS    = 1 // storage containers and what's in them                                                 (upstream: 10)
	sinksS      = 1 // AWESOME Sinks and what's fed into them                                                (upstream: 60)
	hypertubesS = 1 // hypertubes, their entrances and junctions                                             (upstream: 30)
	railsS      = 1 // train tracks, recorded vehicle paths, and which drone ports there are                 (upstream: 60)

	// ---- WHAT MOVES ---------------------------------------------------------------------------------------------

	liveS = 1 // players, vehicles, trains, drones, stations, power totals, sink points, fluid buffers, the depot (upstream: 1)

	// ---- THE WORLD AND PROGRESS ---------------------------------------------------------------------------------

	collectiblesS = 10  // Somersloops, Mercer Spheres, power slugs, Hard Drives still out there             (upstream: 10)
	worldItemsS   = 10  // how much of every item there is in the whole world (Progression)                  (upstream: 10)
	nodesS        = 120 // resource nodes, and which are tapped                                              (upstream: 120)
	milestonesS   = 60  // milestones and research                                                           (upstream: 60)
	recipesS      = 300 // recipes, and what items are worth in the sink                                     (upstream: 300)

	// ---- CHART HISTORY: recorded even with no page open. Smaller makes history.json bigger ------------------------

	powerHistoryS      = 5  // a point on the power charts                                                   (upstream: 5)
	productionHistoryS = 15 // a point on the production, extractor and sink charts                          (upstream: 15)

	// ---- PAGES NOBODY IS LOOKING AT: another browser tab is in front, or the window is minimised or covered ---------

	backgroundS      = 60  // everything above that's quicker than this slows down to it                      (upstream: 60)
	beltsBackgroundS = 300 // belts and pipes                                                                 (upstream: 300)
)

// ################################################################################################################
// ##   End of the settings. The rest hands them to the page and to the cache.                                   ##
// ################################################################################################################

// pageRates: /js/rates.js, the rates the page goes by (RATES, in ms)
func pageRates(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/javascript; charset=utf-8")
	w.Header().Set("Cache-Control", "no-cache")
	ms := map[string]float64{"logistics": logiEveryS, "powerNet": powerNetS, "machines": machinesS, "storage": storageS, "sinks": sinksS,
		"hypertubes": hypertubesS, "rails": railsS, "live": liveS, "collectibles": collectiblesS, "nodes": nodesS, "milestones": milestonesS,
		"recipes": recipesS, "powerHistory": powerHistoryS, "productionHistory": productionHistoryS, "background": backgroundS}
	for k := range ms {
		ms[k] *= 1000
	}
	b, _ := marshal(ms)
	fmt.Fprintf(w, "// from rates.go: change them there\nconst RATES = %s;\n", b)
}

// fresh: an answer this much of its rate old is due again. Not all of it, or whoever asks at that rate would be told
// "not yet" every other time.
const fresh = 0.9

// cacheFor: how long (s) an FRM answer is shared by everyone asking for it, for the lists that don't go by liveS.
var cacheFor = func() map[string]float64 {
	m := map[string]float64{}
	for _, l := range []struct {
		every float64
		eps   []string
	}{
		{beltsS, []string{"getBelts", "getLifts", "getSplitterMerger"}},
		{pipesS, []string{"getPipes", "getPipeJunctions", "getPump"}},
		{powerNetS, []string{"getCables", "getPowerPoles", "getSwitches"}},
		{machinesS, []string{"getFactory", "getExtractor", "getGenerators", "getPowerUsage", "getProdStats"}},
		{storageS, []string{"getStorageInv"}},
		{sinksS, []string{"getResourceSinkBuilding"}},
		{hypertubesS, []string{"getHypertube", "getHyperEntrance", "getHyperJunctions"}},
		{railsS, []string{"getVehiclePaths", "getTrainRails"}},
		{collectiblesS, []string{"getArtifacts", "getPowerSlug", "getDropPod"}},
		{worldItemsS, []string{"getWorldInv"}},
		{nodesS, []string{"getResourceNode"}},
		{milestonesS, []string{"getSchematics", "getResearchTrees"}},
		{recipesS, []string{"getRecipes", "getSinkList"}},
	} {
		for _, ep := range l.eps {
			m[ep] = l.every * fresh
		}
	}
	return m
}()

// secs: a rate as a Duration
func secs(s float64) time.Duration { return time.Duration(s * float64(time.Second)) }
