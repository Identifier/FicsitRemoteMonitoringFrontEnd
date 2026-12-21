package main

import (
	"fmt"
	"strings"
	"unicode/utf8"
)

// Vehicle stations for the Vehicles tab: truck / fluid truck stations, train stations and drone ports,
// combined from FRM's three station lists. Fields FRM doesn't send stay empty (or omitted) — nothing is filled in.

type stationItem struct {
	Name   string  `json:"name"`
	Amount float64 `json:"amount"`
	Max    float64 `json:"max,omitempty"`
}

type stationPower struct {
	CircuitID        float64 `json:"circuitId"`
	FuseTriggered    bool    `json:"fuseTriggered"`
	PowerConsumed    float64 `json:"powerConsumed"`
	MaxPowerConsumed float64 `json:"maxPowerConsumed"`
}

type stationPlatform struct {
	ID        string        `json:"id"`
	Name      string        `json:"name"`
	Mode      string        `json:"mode,omitempty"`
	Status    string        `json:"status,omitempty"`
	Docking   string        `json:"docking,omitempty"`
	Inventory []stationItem `json:"inventory,omitempty"`
}

type stationRow struct {
	ID          string            `json:"id"`
	Kind        string            `json:"kind"` // truck, train, drone
	Type        string            `json:"type"`
	Name        string            `json:"name"`
	Status      string            `json:"status,omitempty"`
	Mode        string            `json:"mode,omitempty"`
	Fuel        []stationItem     `json:"fuel,omitempty"`
	FuelNote    string            `json:"fuelNote,omitempty"`
	Inventory   []stationItem     `json:"inventory,omitempty"`
	Power       *stationPower     `json:"power,omitempty"`
	Paired      string            `json:"paired,omitempty"`
	ReplaceFuel *bool             `json:"replaceFuel,omitempty"` // only when FRM reports the truck-station toggle
	Docked      *float64          `json:"docked,omitempty"`
	Transfer    *float64          `json:"transfer,omitempty"`
	FuelRate    *float64          `json:"fuelRate,omitempty"`
	Platforms   []stationPlatform `json:"platforms,omitempty"`
	Location    *Vec              `json:"location,omitempty"`
}

type truckStationIn struct {
	ID                     string
	Name                   string
	ClassName              string
	Location               *Vec `json:"location"`
	LoadMode               string
	StationStatus          string
	LoadingMode            string
	TransferRate           float64
	FuelRate               float64
	DockVehicleCount       *float64
	Inventory              []Amount
	FuelInventory          []Amount
	PowerInfo              *PowerInfo
	ForceVehicleFuelType   *bool
	ReplaceDifferingFuel   *bool
	ReplaceFuel            *bool
	IsForceVehicleFuelType *bool
}

type trainPlatformIn struct {
	ID            string
	Name          string
	ClassName     string
	LoadingMode   string
	LoadMode      string
	LoadingStatus string
	DockingStatus string
	Inventory     []Amount
}

type trainStationIn struct {
	ID             string
	Name           string
	ClassName      string
	Location       *Vec `json:"location"`
	TransferRate   float64
	CargoInventory []trainPlatformIn
	PowerInfo      *PowerInfo
}

type droneFuelIn struct {
	FuelName              string
	EstimatedFuelCostRate float64
}

type droneStationIn struct {
	ID              string
	Name            string
	ClassName       string
	Location        *Vec `json:"location"`
	InputInventory  []Amount
	OutputInventory []Amount
	FuelInventory   []Amount
	PairedStation   string
	DroneStatus     string
	ActiveFuel      *droneFuelIn
	PowerInfo       *PowerInfo
}

func itemsOf(inv []Amount) []stationItem {
	var out []stationItem
	for _, i := range inv {
		if i.Amount <= 0 || i.Name == "" {
			continue
		}
		out = append(out, stationItem{Name: i.Name, Amount: i.Amount, Max: i.MaxAmount})
	}
	return out
}

func powerOf(p *PowerInfo) *stationPower {
	if p == nil {
		return nil
	}
	id := -1.0
	if p.CircuitID != nil {
		id = *p.CircuitID
	}
	return &stationPower{CircuitID: id, FuseTriggered: p.FuseTriggered, PowerConsumed: p.PowerConsumed, MaxPowerConsumed: p.MaxPowerConsumed}
}

func optFloat(v float64, present bool) *float64 {
	if !present {
		return nil
	}
	v = finite(v)
	return &v
}

// FRM sometimes sends station names with UTF-8 read as Latin-1 ("CafÃ©" for "Café").
func fixFRMName(s string) string {
	if s == "" || (!strings.Contains(s, "Ã") && !strings.Contains(s, "Â")) {
		return s
	}
	b := make([]byte, 0, len(s))
	for _, r := range s {
		if r > 255 {
			return s
		}
		b = append(b, byte(r))
	}
	if utf8.Valid(b) {
		return string(b)
	}
	return s
}

func truckType(class string) string {
	if strings.Contains(class, "Fluid") {
		return "Fluid Truck Station"
	}
	return "Truck Station"
}

// Load / unload when FRM reports it. Live FRM currently puts docking activity in LoadMode (Idle / Transferring)
// and a building state in StationStatus (Producing), so those are not treated as the load/unload setting.
func loadUnload(vals ...string) string {
	for _, v := range vals {
		switch strings.ToLower(strings.TrimSpace(v)) {
		case "loading", "load", "to load":
			return "Loading"
		case "unloading", "unload", "to unload":
			return "Unloading"
		}
	}
	return ""
}

func truckMode(s truckStationIn) string {
	if m := loadUnload(s.LoadingMode, s.LoadMode, s.StationStatus); m != "" {
		return m
	}
	return ""
}

func truckStatus(s truckStationIn) string {
	if s.StationStatus != "" && s.StationStatus != "None" {
		return s.StationStatus
	}
	if s.LoadMode != "" && s.LoadMode != "None" {
		return s.LoadMode
	}
	return ""
}

// The truck station's "Replace differing fuel" toggle, under whichever name FRM ends up using (issue #343).
// nil when FRM doesn't send it, so the table shows "—" instead of a made-up value.
func replaceFuelOf(s truckStationIn) *bool {
	for _, v := range []*bool{s.ForceVehicleFuelType, s.IsForceVehicleFuelType, s.ReplaceDifferingFuel, s.ReplaceFuel} {
		if v != nil {
			return v
		}
	}
	return nil
}

func fromTruckStation(s truckStationIn) stationRow {
	fuel := itemsOf(s.FuelInventory)
	note := ""
	if len(fuel) == 0 {
		note = "empty"
	}
	return stationRow{
		ID: s.ID, Kind: "truck", Type: truckType(s.ClassName), Name: fixFRMName(s.Name),
		Status: truckStatus(s), Mode: truckMode(s), Fuel: fuel, FuelNote: note,
		Inventory: itemsOf(s.Inventory), Power: powerOf(s.PowerInfo),
		ReplaceFuel: replaceFuelOf(s), Docked: s.DockVehicleCount,
		Transfer: optFloat(s.TransferRate, true), FuelRate: optFloat(s.FuelRate, true),
		Location: s.Location,
	}
}

func platformMode(p trainPlatformIn) string {
	if m := loadUnload(p.LoadingMode, p.LoadMode); m != "" {
		return m
	}
	if p.LoadingMode != "" && p.LoadingMode != "None" {
		return p.LoadingMode
	}
	return p.LoadMode
}

func trainMode(plats []trainPlatformIn) string {
	load, unload, other := 0, 0, 0
	seen := map[string]int{}
	for _, p := range plats {
		m := platformMode(p)
		switch m {
		case "Loading":
			load++
		case "Unloading":
			unload++
		case "", "None":
		default:
			other++
			seen[m]++
		}
	}
	var parts []string
	if load > 0 {
		parts = append(parts, fmt.Sprintf("%d loading", load))
	}
	if unload > 0 {
		parts = append(parts, fmt.Sprintf("%d unloading", unload))
	}
	for m, n := range seen {
		parts = append(parts, fmt.Sprintf("%d %s", n, strings.ToLower(m)))
	}
	return strings.Join(parts, " · ")
}

func trainStatus(plats []trainPlatformIn) string {
	for _, p := range plats {
		if p.DockingStatus != "" && p.DockingStatus != "None" && p.DockingStatus != "Idle" {
			return p.DockingStatus
		}
		if p.LoadingStatus != "" && p.LoadingStatus != "None" && p.LoadingStatus != "Idle" && p.LoadingStatus != "Empty Platform" {
			return p.LoadingStatus
		}
	}
	if len(plats) == 0 {
		return "No platforms"
	}
	return "Idle"
}

func fromTrainStation(s trainStationIn) stationRow {
	var inv []Amount
	plats := make([]stationPlatform, 0, len(s.CargoInventory))
	for _, p := range s.CargoInventory {
		inv = append(inv, p.Inventory...)
		plats = append(plats, stationPlatform{
			ID: p.ID, Name: p.Name, Mode: platformMode(p), Status: p.LoadingStatus, Docking: p.DockingStatus,
			Inventory: itemsOf(p.Inventory),
		})
	}
	return stationRow{
		ID: s.ID, Kind: "train", Type: "Train Station", Name: fixFRMName(s.Name),
		Status: trainStatus(s.CargoInventory), Mode: trainMode(s.CargoInventory),
		FuelNote: "electric", Inventory: itemsOf(inv), Power: powerOf(s.PowerInfo),
		Transfer: optFloat(s.TransferRate, true), Platforms: plats, Location: s.Location,
	}
}

func dronePaired(name string) string {
	if name == "" || name == "None" {
		return ""
	}
	return fixFRMName(name)
}

func fromDroneStation(s droneStationIn) stationRow {
	fuel := itemsOf(s.FuelInventory)
	note := ""
	if s.ActiveFuel != nil && s.ActiveFuel.FuelName != "" && s.ActiveFuel.FuelName != "N/A" {
		note = s.ActiveFuel.FuelName
		if len(fuel) == 0 {
			note = s.ActiveFuel.FuelName + " (none stored)"
		}
	} else if len(fuel) == 0 {
		note = "empty"
	}
	inv := append(append([]Amount{}, s.InputInventory...), s.OutputInventory...)
	status := s.DroneStatus
	if status == "None" {
		status = ""
	}
	return stationRow{
		ID: s.ID, Kind: "drone", Type: "Drone Port", Name: fixFRMName(s.Name),
		Status: status, Mode: "", Fuel: fuel, FuelNote: note,
		Inventory: itemsOf(inv), Power: powerOf(s.PowerInfo),
		Paired: dronePaired(s.PairedStation), Location: s.Location,
	}
}

func buildStations() ([]stationRow, error) {
	var out []stationRow
	var firstErr error
	ok := 0
	if trucks, err := frmJSON[[]truckStationIn]("getTruckStation", -1, false); err != nil {
		firstErr = err
	} else {
		ok++
		for _, s := range trucks {
			out = append(out, fromTruckStation(s))
		}
	}
	if trains, err := frmJSON[[]trainStationIn]("getTrainStation", -1, false); err != nil {
		if firstErr == nil {
			firstErr = err
		}
	} else {
		ok++
		for _, s := range trains {
			out = append(out, fromTrainStation(s))
		}
	}
	if drones, err := frmJSON[[]droneStationIn]("getDroneStation", -1, false); err != nil {
		if firstErr == nil {
			firstErr = err
		}
	} else {
		ok++
		for _, s := range drones {
			out = append(out, fromDroneStation(s))
		}
	}
	if ok == 0 {
		if firstErr == nil {
			firstErr = fmt.Errorf("no station lists")
		}
		return nil, firstErr
	}
	if out == nil {
		out = []stationRow{}
	}
	return out, nil
}
