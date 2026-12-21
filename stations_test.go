package main

import (
	"encoding/json"
	"testing"
)

func TestTruckStationRow(t *testing.T) {
	raw := `{
		"ID":"Build_TruckStation_C_1","Name":"Ore Drop","ClassName":"Build_TruckStation_C",
		"location":{"x":1,"y":2,"z":3},
		"LoadMode":"Idle","StationStatus":"Producing","TransferRate":1.5,"FuelRate":0.2,
		"Inventory":[{"Name":"Iron Ore","Amount":50,"MaxAmount":100}],
		"FuelInventory":[{"Name":"Coal","Amount":20,"MaxAmount":100}],
		"PowerInfo":{"CircuitID":4,"PowerConsumed":20,"MaxPowerConsumed":20}
	}`
	var s truckStationIn
	if err := json.Unmarshal([]byte(raw), &s); err != nil {
		t.Fatal(err)
	}
	row := fromTruckStation(s)
	if row.Type != "Truck Station" || row.Name != "Ore Drop" || row.Status != "Producing" {
		t.Fatalf("basic fields: %+v", row)
	}
	if row.Mode != "" {
		t.Fatalf("Idle/Producing is not a load/unload mode, got %q", row.Mode)
	}
	if row.ReplaceFuel != nil {
		t.Fatal("replace-fuel must stay omitted when FRM does not send it")
	}
	if len(row.Fuel) != 1 || row.Fuel[0].Name != "Coal" || row.Fuel[0].Amount != 20 {
		t.Fatalf("fuel: %+v", row.Fuel)
	}
}

func TestTruckReplaceFuelWhenPresent(t *testing.T) {
	on := true
	s := truckStationIn{ID: "a", Name: "A", ClassName: "Build_FluidTruckStation_C", ForceVehicleFuelType: &on, LoadMode: "Unloading"}
	row := fromTruckStation(s)
	if row.Type != "Fluid Truck Station" || row.Mode != "Unloading" {
		t.Fatalf("%+v", row)
	}
	if row.ReplaceFuel == nil || !*row.ReplaceFuel {
		t.Fatal("expected replace-fuel true")
	}
}

func TestTrainStationRow(t *testing.T) {
	s := trainStationIn{
		ID: "Build_TrainStation_C_2", Name: "Yard",
		CargoInventory: []trainPlatformIn{
			{ID: "p1", Name: "Freight Platform", LoadingMode: "Loading", LoadingStatus: "Idle", DockingStatus: "None",
				Inventory: []Amount{{Name: "Plastic", Amount: 10, MaxAmount: 200}}},
			{ID: "p2", Name: "Freight Platform", LoadingMode: "Unloading", LoadingStatus: "Loading", DockingStatus: "Loading",
				Inventory: []Amount{{Name: "Rubber", Amount: 4, MaxAmount: 200}}},
		},
	}
	row := fromTrainStation(s)
	if row.Kind != "train" || row.FuelNote != "electric" || len(row.Fuel) != 0 {
		t.Fatalf("%+v", row)
	}
	if row.Mode != "1 loading · 1 unloading" {
		t.Fatalf("mode %q", row.Mode)
	}
	if row.Status != "Loading" {
		t.Fatalf("status %q", row.Status)
	}
	if len(row.Inventory) != 2 || len(row.Platforms) != 2 {
		t.Fatalf("inv/platforms %+v %+v", row.Inventory, row.Platforms)
	}
}

func TestDroneStationRow(t *testing.T) {
	s := droneStationIn{
		ID: "Build_DroneStation_C_3", Name: "Port", PairedStation: "None", DroneStatus: "No Drone",
		FuelInventory:  nil,
		ActiveFuel:     &droneFuelIn{FuelName: "N/A"},
		InputInventory: []Amount{{Name: "Bauxite", Amount: 100, MaxAmount: 100}},
	}
	row := fromDroneStation(s)
	if row.Paired != "" || row.Status != "No Drone" || row.FuelNote != "empty" {
		t.Fatalf("%+v", row)
	}
	s.PairedStation = "Other Port"
	s.ActiveFuel = &droneFuelIn{FuelName: "Battery"}
	s.FuelInventory = []Amount{{Name: "Battery", Amount: 8, MaxAmount: 200}}
	row = fromDroneStation(s)
	if row.Paired != "Other Port" || len(row.Fuel) != 1 || row.FuelNote != "Battery" {
		t.Fatalf("%+v", row)
	}
}

func TestFixFRMName(t *testing.T) {
	if got := fixFRMName("Café"); got != "Café" {
		t.Fatalf("plain utf-8 changed: %q", got)
	}
	if got := fixFRMName("CafÃ©"); got != "Café" {
		t.Fatalf("double-encoded name: %q", got)
	}
}

func TestLoadUnload(t *testing.T) {
	if loadUnload("Idle", "Producing", "Transferring") != "" {
		t.Fatal("activity strings are not load/unload")
	}
	if loadUnload("Unloading") != "Unloading" || loadUnload("Load") != "Loading" {
		t.Fatal("load/unload names")
	}
}

func TestTruckReplaceFuelAlternateNames(t *testing.T) {
	for _, raw := range []string{
		`{"ID":"a","ReplaceFuel":true}`,
		`{"ID":"a","IsForceVehicleFuelType":true}`,
		`{"ID":"a","ReplaceDifferingFuel":true}`,
	} {
		var s truckStationIn
		if err := json.Unmarshal([]byte(raw), &s); err != nil {
			t.Fatal(err)
		}
		if row := fromTruckStation(s); row.ReplaceFuel == nil || !*row.ReplaceFuel {
			t.Fatalf("%s: expected replace-fuel true, got %+v", raw, row.ReplaceFuel)
		}
	}
	var off truckStationIn
	if err := json.Unmarshal([]byte(`{"ID":"a","ReplaceFuel":false}`), &off); err != nil {
		t.Fatal(err)
	}
	if row := fromTruckStation(off); row.ReplaceFuel == nil || *row.ReplaceFuel {
		t.Fatal("expected replace-fuel false")
	}
}
