import pandas as pd
import numpy as np
import os
import time
import math
from ortools.sat.python import cp_model
import argparse

# --- Constants ---
MAX_WEIGHT = 25000.0
MAX_VOLUME = 90.0
MAX_STACKS = 33  # 33 floor spots
STACK_HEIGHT = 2 # Each stack has 2 slots (Total 66 slots)
MAX_CUSTOMERS = 5
TIME_LIMIT_SEC = 180
GAP_LIMIT = 0.01

def load_data(filepath):
    print("Excel okunuyor...")
    xl = pd.ExcelFile(filepath)
    df_data = xl.parse('Data')
    df_mesafe = xl.parse('Mesafe')
    df_zone = xl.parse('Zone')
    print("Veriler okundu.")
    return df_data, df_mesafe, df_zone

def preprocess_data(df):
    print("Veriler işleniyor...")
    # z003 correction: quantity = volume / 1.363636
    # Prompt: "onların hacimlerini 1,363636 ya bölerek adet kısmını yazıp"

    # Identify z003 rows
    mask_z003 = df['PRD_FRGHT_GRP'] == 'z003'

    # Ensure column is float to avoid FutureWarning
    df['QUA_PCS2_VAL'] = df['QUA_PCS2_VAL'].astype(float)

    # Update quantity (QUA_PCS2_VAL)
    # Note: user said "quantity... maximum 1, minimum fractional".
    # If the original quantity is just a placeholder, we overwrite it.
    df.loc[mask_z003, 'QUA_PCS2_VAL'] = df.loc[mask_z003, 'GRO_VOL_VAL'] / 1.363636

    return df

def get_stack_height(product_group):
    # z001 takes full stack (height 2) because it must be on floor and nothing on top (implied by max 33)
    # Actually prompt says: "z001... max 33... actually 66 fit but heavy so only floor".
    # This implies z001 cannot have anything on top of it? Or just that it must be at bottom?
    # Usually "only floor" means nothing under it.
    # "z001 max 33" implies it consumes the floor space.
    # If z001 is on floor, can z002 be on top?
    # The prompt says: "z001... sadece zemine konulabilir" (only floor).
    # "z002 ve z003... üst üste veya alt alta olabilir"
    # "farklı müşterinin ürünleri üst üste gelemez"
    # If z001 is heavy, putting z002 on top might be allowed if same customer.
    # HOWEVER, the limit "z001 max 33" suggests that if you load 33 z001, the truck is "full" regarding floor space.
    # If you could stack z002 on top of z001, you could fit 33 z001 + 33 z002 = 66 items.
    # Let's assume z001 takes 1 floor slot (height 1) but is heavy/special?
    # Wait, "z001... en fazla 33 adet girebilir... aslında 66 adet sığar".
    # This strongly implies z001 is physically size 1 (of 66), but restricted to 33 due to weight/floor constraint.
    # BUT, if I put 33 z001s, can I put 33 z002s on top?
    # Prompt doesn't explicitly forbid z002 on z001.
    # It just says "z001 only floor".
    # It says "Different customers cannot stack".
    # Strategy:
    # Stack capacity = 2 units.
    # z001 requires "position 0" (bottom). Size = 1.
    # z002/3 can be position 0 or 1. Size = 1.
    # BUT "z001 max 33" is a global constraint per truck.

    # SIMPLIFIED MODEL based on common logistics constraints + prompt:
    # We will treat the truck as having 33 "piles".
    # A pile can hold up to 2 items.
    # z001 must be at the bottom of a pile.
    # If a pile has z001, can it have z002 on top?
    # I will assume YES, provided it's the same customer.
    # This allows hitting 66 total (33 z001 + 33 z002).
    # If I assume z001 takes the WHOLE pile (height 2), then max items = 33 if all z001.
    # Let's look at: "z001 bir araca en fazla 33 adet girebilir." -> Hard limit.
    # "z002 ve z003 bir araca en fazla 66 adet girebilir."

    # I will model it as:
    # Truck has 33 Stacks.
    # Each Stack has capacity 2.
    # Items have size 1.
    # z001 must be at level 0.
    return 1

def run_heuristic(df_items):
    """
    Finds full trucks (> 65 items) for single customers.
    Prioritizes combinations.
    """
    print("Heuristic algoritması çalışıyor (Full araçlar)...")

    # Add a temporary 'status' column to track assigned items
    if 'assigned' not in df_items.columns:
        df_items['assigned'] = False

    trucks = [] # List of lists (item indices)

    # Group by Customer
    customers = df_items['DES_LOC_ID'].unique()

    for cust in customers:
        # Get unassigned items for this customer
        cust_items = df_items[(df_items['DES_LOC_ID'] == cust) & (~df_items['assigned'])].copy()

        if len(cust_items) < 65:
            continue

        # We need to form groups of 66 (max) that satisfy > 65.
        # Actually prompt says: "65 i görünce aracı kapatmasın. 66 ya kadar zorlasın".
        # Logic: Try to fit as many as possible (max 66) into a truck.
        # Constraints:
        #   Max 33 z001.
        #   Max 66 Total.
        #   Max Weight 25000.
        #   Max Vol 90.

        # Priority groups
        # 1. z001 + z002
        # 2. z001 + z003
        # 3. z002 + z003
        # 4. All

        # Since we just want to fill trucks, a greedy approach per customer works.
        # We sort items by some logic or just iterate?
        # Let's try to fill a truck using 'All' types but respecting constraints.
        # The prompt mentions specific priorities for "calculation", but if we can just fill a truck with any valid mix > 65, that's good.
        # I'll implement a greedy filler for the customer.

        while True:
            # Refresh available items for this customer
            available = df_items[(df_items['DES_LOC_ID'] == cust) & (~df_items['assigned'])]
            if len(available) < 65:
                break

            # Greedy attempt: Take up to 66 items
            # Priority: z001, then z002, then z003 (as per list roughly)
            # Actually prompt says z001+z002 first.

            # Let's separate pools
            p_z001 = available[available['PRD_FRGHT_GRP'] == 'z001']
            p_z002 = available[available['PRD_FRGHT_GRP'] == 'z002']
            p_z003 = available[available['PRD_FRGHT_GRP'] == 'z003']

            # Helper to try to build a truck from given pools
            def try_fill(candidates):
                current_truck = []
                w, v, c_z001 = 0, 0, 0

                # Sort candidates? Maybe largest volume first to pack efficiently?
                # Or just take them.
                for idx, row in candidates.iterrows():
                    # Check constraints
                    if len(current_truck) >= 66: break
                    if w + row['GRO_WEI_VAL'] > MAX_WEIGHT: continue
                    if v + row['GRO_VOL_VAL'] > MAX_VOLUME: continue

                    is_z001 = (row['PRD_FRGHT_GRP'] == 'z001')
                    if is_z001 and c_z001 >= 33: continue

                    # Add
                    current_truck.append(idx)
                    w += row['GRO_WEI_VAL']
                    v += row['GRO_VOL_VAL']
                    if is_z001: c_z001 += 1

                return current_truck

            # Strategy 1: z001 + z002
            subset1 = pd.concat([p_z001, p_z002])
            truck_idxs = try_fill(subset1)

            if len(truck_idxs) <= 65:
                # Strategy 2: z001 + z003
                subset2 = pd.concat([p_z001, p_z003])
                truck_idxs_2 = try_fill(subset2)
                if len(truck_idxs_2) > len(truck_idxs):
                    truck_idxs = truck_idxs_2

            if len(truck_idxs) <= 65:
                # Strategy 3: z002 + z003
                subset3 = pd.concat([p_z002, p_z003])
                truck_idxs_3 = try_fill(subset3)
                if len(truck_idxs_3) > len(truck_idxs):
                    truck_idxs = truck_idxs_3

            if len(truck_idxs) <= 65:
                 # Strategy 4: All
                subset4 = available
                truck_idxs_4 = try_fill(subset4)
                if len(truck_idxs_4) > len(truck_idxs):
                    truck_idxs = truck_idxs_4

            # Final check
            if len(truck_idxs) > 65:
                # Commit truck
                df_items.loc[truck_idxs, 'assigned'] = True
                trucks.append(truck_idxs)
                print(f"  Müşteri {cust} için tam araç oluşturuldu: {len(truck_idxs)} parça.")
            else:
                # Cannot make a >65 truck for this customer anymore
                break

    return trucks, df_items

def solve_remaining(df_items, df_mesafe, df_zone, start_vehicle_id):
    """
    CP-SAT solver for remaining items.
    """
    remaining = df_items[~df_items['assigned']].copy().reset_index() # Keep original index in 'index' col
    if remaining.empty:
        print("Solver için kalan parça yok.")
        return []

    print(f"Solver çalışıyor... İşlenecek parça sayısı: {len(remaining)}")

    model = cp_model.CpModel()

    # -- Data Preparation --
    num_items = len(remaining)
    # Estimate max vehicles. Worst case 1 item per truck? No.
    # Lower bound: Total Weight / 25000 or Total Vol / 90 or Count / 66.
    total_w = remaining['GRO_WEI_VAL'].sum()
    total_v = remaining['GRO_VOL_VAL'].sum()

    min_trucks_w = math.ceil(total_w / MAX_WEIGHT)
    min_trucks_v = math.ceil(total_v / MAX_VOLUME)
    min_trucks_c = math.ceil(num_items / 66)

    # Heuristic upper bound
    num_vehicles = max(min_trucks_w, min_trucks_v, min_trucks_c) + int(num_items * 0.2) + 5
    # Cap vehicles to num_items to avoid huge memory usage if num_items is small
    num_vehicles = min(num_vehicles, num_items)

    print(f"  Tahmini araç sayısı tavanı: {num_vehicles}")

    # Indexes
    all_items = range(num_items)
    all_vehicles = range(num_vehicles)

    # Variables
    # x[i, v] = 1 if item i is in vehicle v
    x = {}
    for i in all_items:
        for v in all_vehicles:
            x[i, v] = model.NewBoolVar(f'x_{i}_{v}')

    # y[v] = 1 if vehicle v is used
    y = {}
    for v in all_vehicles:
        y[v] = model.NewBoolVar(f'y_{v}')

    # -- Constraints --

    # 1. Each item assigned to exactly 1 vehicle
    # (Optional: Allow skipping items if specified in prompt "if dramatically reduces efficiency",
    # but prompt says "number of skipped items should not be many".
    # We'll enforce all assigned for now, or use a penalty for unassigned.)
    # Let's add a dummy "unassigned" state? No, let's try to assign all first.
    for i in all_items:
        model.Add(sum(x[i, v] for v in all_vehicles) == 1)

    # 2. Vehicle Capacity (Weight, Volume, Counts)
    item_weights = remaining['GRO_WEI_VAL'].tolist()
    item_vols = remaining['GRO_VOL_VAL'].tolist()
    item_is_z001 = (remaining['PRD_FRGHT_GRP'] == 'z001').astype(int).tolist()

    for v in all_vehicles:
        # Link x and y: if any x[i,v] is 1, y[v] must be 1
        model.Add(sum(x[i, v] for i in all_items) <= 66 * y[v]) # also enforces max 66 count

        # Weight
        model.Add(sum(x[i, v] * int(item_weights[i]) for i in all_items) <= int(MAX_WEIGHT))
        # Note: CP-SAT works with integers. Round weights?
        # Let's scale up if needed or just cast to int if precision allows.
        # Weights are usually kg. Int is fine.

        # Volume
        # Volume is float (m3). Scale by 1000.
        model.Add(sum(x[i, v] * int(item_vols[i] * 1000) for i in all_items) <= int(MAX_VOLUME * 1000))

        # z001 limit
        model.Add(sum(x[i, v] * item_is_z001[i] for i in all_items) <= 33)

    # 3. Max 5 Customers per Vehicle
    # z[v, c] = 1 if customer c is in vehicle v
    customer_list = remaining['DES_LOC_ID'].unique().tolist()
    customer_map = {c: idx for idx, c in enumerate(customer_list)}
    item_cust_ids = [customer_map[c] for c in remaining['DES_LOC_ID']]

    z = {}
    for v in all_vehicles:
        for c_idx in range(len(customer_list)):
            z[v, c_idx] = model.NewBoolVar(f'z_{v}_{c_idx}')

    for i in all_items:
        c_idx = item_cust_ids[i]
        for v in all_vehicles:
            # if item i is in v, then z[v, c] must be 1
            model.AddImplication(x[i, v], z[v, c_idx])

    for v in all_vehicles:
        model.Add(sum(z[v, c_idx] for c_idx in range(len(customer_list))) <= MAX_CUSTOMERS)

    # 3b. Zone Compatibility (New Feature)
    # The Zone sheet defines if we can go from Zone A to Zone B.
    # We should ensure that for all customers in a vehicle, there exists a valid path or they are compatible.
    # Simplified Check: All customers in a vehicle must be "compatible" with each other based on Zone data?
    # Or simpler: Customers must belong to the SAME zone, OR allow multi-zone if defined in Zone sheet.
    # Let's build a compatibility matrix based on Zone sheet.
    # df_zone columns: KAYNAK_ZONE, HEDEF_ZONE, MESAFE.
    # If a row exists, it's possible. (Distance > 0 or 0).

    # Map Zones to IDs
    unique_zones = df_zone['KAYNAK_ZONE'].unique().tolist()
    # Add any zones from items that might be missing in zone sheet (safety)
    for z_name in remaining['CONSIGNEE_ZONE'].unique():
        if z_name not in unique_zones:
            unique_zones.append(z_name)

    zone_map = {z_name: i for i, z_name in enumerate(unique_zones)}
    num_zones = len(unique_zones)

    # Build Adjacency Matrix
    # valid_transitions[z1][z2] = True if z1 -> z2 is possible.
    valid_transitions = [[False] * num_zones for _ in range(num_zones)]
    # Assume same zone is always valid
    for i in range(num_zones):
        valid_transitions[i][i] = True

    for _, row in df_zone.iterrows():
        try:
            z1 = zone_map.get(row['KAYNAK_ZONE'])
            z2 = zone_map.get(row['HEDEF_ZONE'])
            if z1 is not None and z2 is not None:
                valid_transitions[z1][z2] = True
        except:
            pass

    # Constraint: If vehicle v has customers c1 and c2 (c1 != c2),
    # and they are in different zones z1 and z2,
    # then either z1->z2 is valid OR z2->z1 is valid (since we can optimize order).
    # Actually, if we have 3 zones A, B, C, we need a valid chain.
    # Given Max 5 customers, checking chain validity is complex in CP-SAT.
    # Relaxed Constraint: All pairs in a vehicle must have at least one direction valid?
    # Or stricter: All customers must be in the SAME zone or "Compatible Neighbor" zones.
    # Let's enforce: If a vehicle visits Zone A and Zone B, valid_transitions[A][B] OR valid_transitions[B][A] must be true.
    # Even stricter: Just forbid incompatible zones.

    # Get Zone ID for each customer
    customer_zone_ids = []
    for c in customer_list:
        # Find zone of this customer from data
        # Assume customer belongs to one zone (take first occurrence)
        z_name = df_items[df_items['DES_LOC_ID'] == c].iloc[0]['CONSIGNEE_ZONE']
        customer_zone_ids.append(zone_map.get(z_name, -1))

    # Add constraint: For every pair of customers (c1, c2) in vehicle v:
    # If zones are different, check compatibility.
    for v in all_vehicles:
        for c1_idx in range(len(customer_list)):
            for c2_idx in range(c1_idx + 1, len(customer_list)):
                 z1 = customer_zone_ids[c1_idx]
                 z2 = customer_zone_ids[c2_idx]

                 if z1 == -1 or z2 == -1: continue
                 if z1 == z2: continue

                 # If zones are incompatible in BOTH directions, forbid them together
                 if not valid_transitions[z1][z2] and not valid_transitions[z2][z1]:
                     # forbid c1 and c2 in same vehicle
                     # Implies: not (z[v, c1] AND z[v, c2])
                     # bool_or([not z1, not z2])
                     model.AddBoolOr([z[v, c1_idx].Not(), z[v, c2_idx].Not()])

    # 4. Stacking / Same Customer Rule
    # "Different customers cannot stack".
    # Implementation:
    # We allocate 33 "Stacks" per vehicle.
    # Each item i assigned to vehicle v must also be assigned to a stack s (0..32).
    # Variables: placement[i, v, s]
    # This explodes variables: Items * Vehicles * Stacks.
    # 300 items * 10 vehicles * 33 stacks = 100,000 vars. Might be heavy.
    # Optimization: Only define placement for assigned vehicle.
    # Alternative: Use "Reservoir" or checking compatibility.
    # Constraint: For a vehicle v, and for any two items i and j in v:
    # If Cust(i) != Cust(j), they cannot share a stack.
    # This is equivalent to Bin Packing items into 33 bins (stacks) per vehicle,
    # where each bin can only hold items of ONE customer.
    # Capacity of bin = 2. Size(z001)=2 (needs full), Size(z002/3)=1.

    # Since we have global constraints (Weight, Vol), let's decompose?
    # Or simplified check:
    # Total z001 (size 2) + ceil(Total z002_3 / 2) ?
    # Not exactly.
    # If I have 1 z002 (Cust A) and 1 z002 (Cust B), they need 2 stacks.
    # If I have 1 z002 (Cust A) and 1 z002 (Cust A), they need 1 stack.
    # So, for each vehicle, sum( ceil( Count(Cust, z002_3) / 2 ) + Count(Cust, z001) ) <= 33.
    # This formula exactly counts the stacks needed!
    #   Count(Cust, z001) items take 1 stack each.
    #   Count(Cust, z002_3) items take 0.5 stack each, but must be grouped by customer.
    #   So we sum up stack usage per customer.

    for v in all_vehicles:
        # Calculate stack usage per customer
        stacks_used = []
        for c_idx in range(len(customer_list)):
            # Items of this customer in this vehicle
            # This is non-linear if we construct it directly from x.
            # But we can linearize:
            # stacks_c = count_z001 + (count_others + 1) // 2
            # Let count_others_c be the number of z002/3 for customer c in v.
            # stacks_others_c >= count_others_c / 2
            # stacks_others_c is integer.

            # Var for count of z001
            c_z001 = model.NewIntVar(0, 33, f'cz1_{v}_{c_idx}')
            model.Add(c_z001 == sum(x[i, v] for i in all_items if item_cust_ids[i] == c_idx and item_is_z001[i]))

            # Var for count of others
            c_others = model.NewIntVar(0, 66, f'co_{v}_{c_idx}')
            model.Add(c_others == sum(x[i, v] for i in all_items if item_cust_ids[i] == c_idx and not item_is_z001[i]))

            # Var for stacks used by others: s_o = ceil(c_others / 2)
            # 2 * s_o >= c_others
            s_others = model.NewIntVar(0, 33, f'so_{v}_{c_idx}')
            model.Add(2 * s_others >= c_others)
            # To make it tight (ceil), we need to minimize it or add 2*s_others < c_others + 2...
            # But since we are constrained by Max 33, the solver will try to fit them.
            # However, if we don't force it to be the ceil, the solver could pick s_others=33 even if c_others=0 (if we only had >=).
            # But here we are summing s_others to be <= 33. So the solver wants s_others to be small.
            # The constraint "Sum <= 33" provides pressure to minimize s_others.
            # Wait, no. The solver wants to fit items. It wants "Sum of usage <= Capacity".
            # The usage is fixed by the items selected.
            # Usage = c_z001 + s_others.
            # We need s_others to be the accurate representation of space needed.
            # s_others must be at least ceil(c_others/2).
            # s_others = (c_others + 1) // 2 ? Integer division in CP-SAT?
            # model.AddDivisionEquality(s_others, c_others + 1, 2) ?
            # Not directly available for vars + constant.
            # But we can enumerate:
            # If c_others=0 -> s=0
            # c_others=1,2 -> s=1
            # c_others=3,4 -> s=2
            # ...
            # We can use a small boolean lookup or just:
            # 2 * s_others >= c_others
            # 2 * s_others <= c_others + 1
            model.Add(2 * s_others >= c_others)
            model.Add(2 * s_others <= c_others + 1)

            stacks_used.append(c_z001 + s_others)

        # Total stacks in vehicle <= 33
        model.Add(sum(stacks_used) <= MAX_STACKS)

    # -- Objective --
    # 1. Minimize Vehicles (Primary)
    # 2. Minimize Distance (Secondary)
    # 3. Minimize Stops (Tertiary)

    # Calculate Distances for Objective
    # df_mesafe: FROM, TO, DISTANCE
    # We assume Source -> Customer distance is available.
    # Create map: (Source, Cust) -> Dist
    dist_map = {} # (c_idx) -> dist
    source_loc = remaining['SRC_LOC_IDTRQ'].iloc[0] # Assume one source for remaining

    for c_idx, c_name in enumerate(customer_list):
        # Look for Source -> Customer
        d_row = df_mesafe[(df_mesafe['FROM'] == source_loc) & (df_mesafe['TO'] == c_name)]
        if not d_row.empty:
            dist_map[c_idx] = d_row.iloc[0]['DISTANCE']
        else:
            # Try reverse? Or default large
            dist_map[c_idx] = 1000

    # Objective term: Total Distance
    # Since we can't solve TSP, we approximate distance as:
    # Sum of distances of customers visited? No.
    # Max distance of customers in vehicle (Furthest point) + local detours?
    # Simple proxy: Sum(z[v, c] * Dist(Source, c)) is loose.
    # Better: Minimize Max Distance per vehicle + Sum of distances between chosen customers?
    # Given time, simple proxy: Sum(z[v, c] * Dist(Source, c)).
    # This encourages choosing customers close to source, but doesn't necessarily cluster them.
    # BUT, the Zone Compatibility constraint forces clustering by Zone.
    # So within a Zone, minimizing stops and vehicle count is usually enough.
    # We will add a small cost for distance to prefer closer customers if choices equal.

    obj_vehicles = sum(y[v] for v in all_vehicles)
    obj_stops = sum(z[v, c_idx] for v in all_vehicles for c_idx in range(len(customer_list)))
    obj_dist_proxy = sum(z[v, c_idx] * int(dist_map.get(c_idx, 0)) for v in all_vehicles for c_idx in range(len(customer_list)))

    # Weights: Vehicle >> Stops >> Distance
    model.Minimize(obj_vehicles * 1000000 + obj_stops * 1000 + obj_dist_proxy)

    # Solver Setup
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = TIME_LIMIT_SEC

    # "İşlemci çekirdeklerini tüm çekirdeklerin tamamının 2 eksiğini kullanmalı"
    num_cores = os.cpu_count()
    if num_cores and num_cores > 2:
        solver.parameters.num_workers = num_cores - 2
    else:
        solver.parameters.num_workers = 1

    solver.parameters.relative_gap_limit = GAP_LIMIT
    solver.parameters.log_search_progress = True

    status = solver.Solve(model)

    results = []

    if status == cp_model.OPTIMAL or status == cp_model.FEASIBLE:
        print(f"Solver tamamlandı. Durum: {solver.StatusName(status)}")
        print(f"Amaç Değeri: {solver.ObjectiveValue()}")

        for v in all_vehicles:
            if solver.Value(y[v]) == 1:
                # Get items
                v_items = []
                for i in all_items:
                    if solver.Value(x[i, v]) == 1:
                        # Map back to original dataframe index
                        original_idx = remaining.iloc[i]['index']
                        v_items.append(original_idx)
                if v_items:
                    results.append(v_items)
    else:
        print("Çözüm bulunamadı veya süre doldu.")

    return results

def main():
    start_time = time.time()

    # 1. Load
    if not os.path.exists('data.xlsx'):
        print("Hata: data.xlsx bulunamadı.")
        return

    df_data, df_mesafe, df_zone = load_data('data.xlsx')

    # 2. Preprocess
    df_data = preprocess_data(df_data)

    # 3. Heuristic
    heuristic_trucks, df_data = run_heuristic(df_data)

    # 4. Solver
    solver_trucks = solve_remaining(df_data, df_mesafe, df_zone, start_vehicle_id=len(heuristic_trucks)+1)

    # 5. Output Results
    all_trucks = heuristic_trucks + solver_trucks

    print("\n--- SONUÇLAR ---")
    print(f"Toplam Navlun Birimi: {len(df_data)}")

    assigned_count = sum(len(t) for t in all_trucks)
    print(f"Planlanan Navlun Birimi: {assigned_count}")
    print(f"Toplam Araç Sayısı: {len(all_trucks)}")

    # Calculate Average Volume Fill
    total_vol_fill = 0
    export_data = []

    for idx, truck_indices in enumerate(all_trucks):
        vehicle_id = idx + 1
        truck_items = df_data.loc[truck_indices]

        # Stats
        vol_sum = truck_items['GRO_VOL_VAL'].sum()
        fill_rate = (vol_sum / MAX_VOLUME) * 100
        total_vol_fill += fill_rate

        # Prepare export
        for _, row in truck_items.iterrows():
            export_data.append({
                'ARAC_NO': vehicle_id,
                'NAVLUN_BIRIMI': row['TOR_ID']
            })

    avg_fill = total_vol_fill / len(all_trucks) if all_trucks else 0
    print(f"Ortalama Hacimsel Doluluk: %{avg_fill:.2f}")

    # Excel Export
    df_export = pd.DataFrame(export_data)
    df_export.to_excel('sonuc.xlsx', index=False)
    print("Sonuçlar 'sonuc.xlsx' dosyasına yazıldı.")

    elapsed = time.time() - start_time
    print(f"Toplam Süre: {elapsed:.2f} saniye.")

if __name__ == "__main__":
    main()
