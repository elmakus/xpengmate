defmodule TeslaMate.LocationsAddressesTest do
  use TeslaMate.DataCase

  alias TeslaMate.{Locations, Repo}
  alias TeslaMate.Locations.Address

  describe "addresses" do
    @valid_attrs %{
      city: "some city",
      county: "some county",
      country: "some country",
      display_name: "some display_name",
      house_number: "some house_number",
      latitude: 20.5,
      longitude: 120.5,
      name: "some name",
      neighbourhood: "some neighbourhood",
      osm_id: 42,
      osm_type: "way",
      postcode: "some postcode",
      raw: %{},
      road: "some road",
      state: "some state",
      state_district: "some state_district"
    }
    @update_attrs %{
      city: "some updated city",
      county: "some updated county",
      country: "some updated country",
      display_name: "some updated display_name",
      house_number: "some updated house_number",
      latitude: -20.7,
      longitude: -112.7,
      name: "some updated name",
      neighbourhood: "some updated neighbourhood",
      osm_id: 43,
      osm_type: "road",
      postcode: "some updated postcode",
      raw: %{},
      road: "some updated road",
      state: "some updated state",
      state_district: "some updated state_district"
    }
    @invalid_attrs %{
      city: nil,
      county: nil,
      country: nil,
      display_name: nil,
      house_number: nil,
      latitude: nil,
      longitude: nil,
      name: nil,
      neighbourhood: nil,
      osm_id: nil,
      osm_type: nil,
      postcode: nil,
      raw: nil,
      road: nil,
      state: nil,
      state_district: nil
    }

    def address_fixture(attrs \\ %{}) do
      {:ok, address} =
        attrs
        |> Enum.into(@valid_attrs)
        |> Locations.create_address()

      address
    end

    test "create_address/1 with valid data creates a address" do
      assert {:ok, %Address{} = address} = Locations.create_address(@valid_attrs)
      assert address.city == "some city"
      assert address.county == "some county"
      assert address.country == "some country"
      assert address.display_name == "some display_name"
      assert address.house_number == "some house_number"
      assert address.latitude == Decimal.new("20.500000")
      assert address.longitude == Decimal.new("120.500000")
      assert address.name == "some name"
      assert address.neighbourhood == "some neighbourhood"
      assert address.osm_id == 42
      assert address.osm_type == "way"
      assert address.postcode == "some postcode"
      assert address.raw == %{}
      assert address.road == "some road"
      assert address.state == "some state"
      assert address.state_district == "some state_district"
    end

    test "create_address/1 with invalid data returns error changeset" do
      assert {:error, %Ecto.Changeset{} = changeset} = Locations.create_address(@invalid_attrs)

      assert errors_on(changeset) == %{
               display_name: ["can't be blank"],
               latitude: ["can't be blank"],
               longitude: ["can't be blank"],
               osm_id: ["can't be blank"],
               osm_type: ["can't be blank"],
               raw: ["can't be blank"]
             }
    end

    test "update_address/2 with valid data updates the address" do
      address = address_fixture()
      assert {:ok, %Address{} = address} = Locations.update_address(address, @update_attrs)
      assert address.city == "some updated city"
      assert address.county == "some updated county"
      assert address.country == "some updated country"
      assert address.display_name == "some updated display_name"
      assert address.house_number == "some updated house_number"
      assert address.latitude == Decimal.new("-20.700000")
      assert address.longitude == Decimal.new("-112.700000")
      assert address.name == "some updated name"
      assert address.neighbourhood == "some updated neighbourhood"
      assert address.osm_id == 43
      assert address.osm_type == "road"
      assert address.postcode == "some updated postcode"
      assert address.raw == %{}
      assert address.road == "some updated road"
      assert address.state == "some updated state"
      assert address.state_district == "some updated state_district"
    end

    test "update_address/2 with invalid data returns error changeset" do
      address = address_fixture()
      assert {:error, %Ecto.Changeset{}} = Locations.update_address(address, @invalid_attrs)
    end
  end

  describe "find_address/1 " do
    test "disabled geocoding preserves existing addresses" do
      Application.put_env(:teslamate, :external_geocoding, false)
      on_exit(fn -> Application.put_env(:teslamate, :external_geocoding, true) end)
      existing = address_fixture()
      assert {:error, :geocoding_disabled} = Locations.find_address(%{latitude: 0, longitude: 0})

      assert {:error, :missing_coordinates} =
               Locations.find_address(%{latitude: nil, longitude: nil})

      assert {:ok, []} = Locations.fetch_localized_addresses("en")
      assert [^existing] = Repo.all(Address)
    end

    test "repair fills the missing end without replacing a manually set start" do
      alias TeslaMate.{Log, Repair}
      {:ok, car} = Log.create_car(%{eid: 218, vid: 218, vin: "SYNTH218", model: "M3"})
      {:ok, drive} = Log.start_drive(car)

      t = DateTime.utc_now()

      {:ok, start} =
        Log.insert_position(drive, %{date: t, gps_as_of: t, latitude: 0, longitude: 0})

      {:ok, stop} =
        Log.insert_position(drive, %{
          date: DateTime.add(t, 1),
          gps_as_of: DateTime.add(t, 1),
          latitude: 52.019687,
          longitude: 8.526041
        })

      existing = address_fixture()

      {1, _} =
        Repo.update_all(from(d in Log.Drive, where: d.id == ^drive.id),
          set: [
            start_position_id: start.id,
            end_position_id: stop.id,
            start_address_id: existing.id
          ]
        )

      Application.put_env(:teslamate, :external_geocoding, false)
      on_exit(fn -> Application.put_env(:teslamate, :external_geocoding, true) end)
      assert {:noreply, _} = Repair.handle_cast(:repair, %Repair.State{limit: 10})
      assert Repo.get!(Log.Drive, drive.id).end_address_id == nil
      Application.put_env(:teslamate, :external_geocoding, true)
      assert {:noreply, _} = Repair.handle_cast(:repair, %Repair.State{limit: 10})
      updated = Repo.get!(Log.Drive, drive.id)
      assert updated.start_address_id == existing.id
      assert Repo.get!(Address, updated.end_address_id).city == "Bielefeld"
    end

    test "repair never sends legacy coordinates lacking an in-session acquisition" do
      alias TeslaMate.{Log, Repair}
      {:ok, car} = Log.create_car(%{eid: 219, vid: 219, vin: "SYNTH219", model: "M3"})
      {:ok, drive} = Log.start_drive(car)
      t = DateTime.utc_now()
      {:ok, point} = Log.insert_position(drive, %{date: t, latitude: 0, longitude: 0})

      from(d in Log.Drive, where: d.id == ^drive.id)
      |> Repo.update_all(set: [start_position_id: point.id, end_position_id: point.id])

      assert {:noreply, _} = Repair.handle_cast(:repair, %Repair.State{limit: 10})
      refute Repo.exists?(Address)
      refute Repo.get!(Log.Drive, drive.id).end_address_id
    end

    test "looks up and creates a new address" do
      assert {:ok, %Address{} = address} =
               Locations.find_address(%{latitude: 52.019596, longitude: 8.526318})

      assert address.osm_id == 103_619_766
      assert address.city == "Bielefeld"

      assert [maddress] = Repo.all(Address)
      assert address == maddress

      assert {:ok, %Address{} = ^address} =
               Locations.find_address(%{latitude: 52.019687, longitude: 8.526041})

      assert [^address] = Repo.all(Address)
    end

    test "spaces the lookups of all processes" do
      # Nominatim has had a break since the requests of earlier tests
      :ok = GeocoderMock.advance(:timer.minutes(1))
      :ok = GeocoderMock.report_pauses()

      lookup = fn position -> Task.async(fn -> Locations.find_address(position) end) end

      tasks = [
        lookup.(%{latitude: 52.019596, longitude: 8.526318}),
        lookup.(%{latitude: 52.514521, longitude: 13.350144})
      ]

      assert [{:ok, %Address{}}, {:ok, %Address{}}] = Task.await_many(tasks)

      # one of them right away, the other one after the interval
      assert_received {:pause, 1500, checked_out?: false}
      refute_received {:pause, _, _}
    end

    test "returns the error if the lookup fails" do
      assert {:error, :induced_error} = Locations.find_address(%{latitude: 89.9, longitude: 99.9})
      assert [] = Repo.all(Address)
    end

    test "an unknown-address placeholder has no OSM identity or stored location" do
      assert {:error, :no_osm_identity} =
               Locations.find_address(%{latitude: -89.9, longitude: -99.9})

      refute Repo.exists?(Address)
    end
  end
end
