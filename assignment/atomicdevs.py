from pypdevs.DEVS import AtomicDEVS
from environment import *
import abc
import dataclasses
from typing import Optional


# ============================================================================
# IMPORTANT: PyPDEVS List Wrapping
# ============================================================================
# This version of PyPDEVS requires all outputs to be wrapped in lists.
#
# When sending output:
#   return {self.out_port: [value]}  # Wrap in list
#
# When receiving input:
#   value = inputs[self.in_port]
#   if isinstance(value, list):      # Unwrap if needed
#       value = value[0]
#
# This applies to:
# - Products sent between components
# - Capacity notifications (integers) sent from Machines to Router
# ============================================================================

# ============================================================================
# Router: Dispatches products to machines based on their recipe
# ============================================================================

@dataclasses.dataclass
class RouterState:
    """
    State of the Router.

    You will need to track:
    - Products waiting to be dispatched (queue/buffer)
    - Which machines are available (and their remaining capacities)
    - IMPORTANT: Which product_type each machine is currently batching (None if empty)
      * Machines can only process one product type at a time
      * When dispatching, only send products matching the machine's current batch type
      * Reset batch type when machine becomes empty (capacity = full capacity)
    - Routing time for the current product being dispatched
    - Any other information needed for your dispatching strategy
    """
    queue: list = dataclasses.field(default_factory=list)
    machine_capacities: dict = dataclasses.field(default_factory=dict)
    machine_batching_type: dict = dataclasses.field(default_factory=dict)
    dispatching_product: object = None
    dispatching_to_machine: str = None
    dispatch: bool = False
    remaining_time: float = float('inf')

    # Queue statistics tracking
    last_time: float = 0.0
    total_queue_area: float = 0.0

    def __init__(self, machine_names, machine_capacities):
        self.machine_capacities = dict(machine_capacities)
        self.queue = []
        self.machine_batching_type = {m_name: None for m_name in machine_names}

    def __repr__(self):
        return f"RouterState(queue={len(self.queue)}, dispatching={self.dispatching_product is not None})"


class AbstractRouter(AtomicDEVS):
    """
    Abstract base class for routers.

    The router takes time to dispatch products, with larger products taking longer.
    Routing time = product.size x routing_time_per_size

    The Router receives products from:
    - Generator (new products entering the system)
    - Machines (products that have completed an operation)

    The Router sends products to:
    - Machines (for their next operation)
    - Sink (if all operations are complete)

    You need to define appropriate input/output ports and implement the DEVS functions.
    """

    def __init__(self, name: str, machine_names: list[str], machine_capacities: dict,
                 routing_time_per_size: float = 30.0):
        super().__init__(name)

        self.machine_names = machine_names
        self.routing_time_per_size = routing_time_per_size
        self.full_capacities = dict(machine_capacities)  # Store full capacities for batch type reset

        # Input ports
        self.in_product_gen = self.addInPort("in_product_gen")
        self.in_products_machines = {}
        self.in_capacity_machines = {}

        for machine_name in machine_names:
            self.in_products_machines[machine_name] = self.addInPort(f"in_product_{machine_name}")
            self.in_capacity_machines[machine_name] = self.addInPort(f"in_capacity_{machine_name}")

        # Output ports
        self.out_products_machines = {}
        for machine_name in machine_names:
            self.out_products_machines[machine_name] = self.addOutPort(f"out_product_{machine_name}")
        self.out_product_sink = self.addOutPort("out_product_sink")

        # State
        self.state = RouterState(machine_names=machine_names, machine_capacities=machine_capacities)

    @abc.abstractmethod
    def _selectProduct(self, waiting_products: list[Product]) -> Optional[Product]:
        """
        Select which product to dispatch next from a list of waiting products.
        This method should be implemented by subclasses (FIFORouter, PriorityRouter).

        Args:
            waiting_products: List of products waiting for the same machine

        Returns:
            The selected product, or None if list is empty
        """
        pass

    def _updateQueueStats(self, current_time):
        """Update queue statistics tracking."""
        time_delta = current_time - self.state.last_time
        self.state.total_queue_area += len(self.state.queue) * time_delta
        self.state.last_time = current_time

    def _getAvailableMachinesForProduct(self, product):
        """
        Get list of physical machines that can process this product's current step.
        A machine can process a product if:
        1. Its name exactly matches the recipe step, OR
        2. Its base name matches (e.g., "A_new" can process recipe step "A")
        """
        if product.current_step >= len(product.recipe):
            return []  # no more steps

        recipe_step = product.recipe[product.current_step]
        available = []

        # check which can perform this recipe
        for machine_name in self.machine_names:
            if machine_name.split("_")[0] == recipe_step:
                available.append(machine_name)

        return available

    def get_dispatch_candidate(self):
        machine_candidates = {m: [] for m in self.machine_names}

        for product in self.state.queue:
            if product.current_step >= len(product.recipe):
                # goes to sink handled separetely
                continue

            available_machines = self._getAvailableMachinesForProduct(product)
            for machine in available_machines:
                machine_candidates[machine].append(product)

        for machine_name in self.machine_names:
            candidates = machine_candidates[machine_name]
            if not candidates:
                continue

            remaining_capacity = self.state.machine_capacities.get(machine_name, 0)
            batch_type = self.state.machine_batching_type.get(machine_name)

            # must fit capacity and match batch type
            valid_candidates = []
            for p in candidates:
                if p.size <= remaining_capacity:
                    if batch_type is None or p.product_type == batch_type:
                        valid_candidates.append(p)

            if valid_candidates:
                selected = self._selectProduct(valid_candidates)
                return selected, machine_name

        # check for products going o sink
        sink_candidates = [p for p in self.state.queue if p.current_step >= len(p.recipe)]
        if sink_candidates:
            selected = self._selectProduct(sink_candidates)
            return selected, None
        return None, None
    
    def try_dispatch(self):
        """Attempt to find a product to dispatch."""
        if self.state.dispatching_product is not None:
            return  # already dispatching

        self.state.dispatching_product, self.state.dispatching_to_machine = self.get_dispatch_candidate()
        if self.state.dispatching_product is not None:
            product = self.state.dispatching_product
            self.state.remaining_time = product.size * self.routing_time_per_size
            self.state.dispatch = False
        else:
            self.state.remaining_time = float('inf')

    def extTransition(self, inputs):
        # - Handle products arriving from generator or machines
        # - Update machine availability information if machines notify you
        # - Update queue statistics when queue length changes
        # - Decide if you can dispatch a product
        if self.state.dispatching_product is not None:
            self.state.remaining_time -= self.elapsed

        queue_length_before = len(self.state.queue)

        # capacity notifications
        for machine_name, port in self.in_capacity_machines.items():
            if port in inputs:
                capacity = inputs[port][0]

                self.state.machine_capacities[machine_name] = capacity

                # Reset batch type when machine is empty (returns to full capacity)
                full_capacity = self.full_capacities.get(machine_name, float('inf'))
                if capacity == full_capacity:
                    self.state.machine_batching_type[machine_name] = None

                # Router was dispatching to this machine, but now processing has started
                if capacity == 0 and self.state.dispatching_to_machine == machine_name:
                    self.state.dispatching_to_machine = None
                    self.state.dispatching_product = None

        # handle incoming products from generator
        if self.in_product_gen in inputs:
            product = inputs[self.in_product_gen][0]
            self.state.queue.append(product)

        # handle products returning from machines
        for machine_name, port in self.in_products_machines.items():
            if port in inputs:
                product = inputs[port][0]
                product.current_step += 1
                self.state.queue.append(product)

        self.try_dispatch()

        if len(self.state.queue) != queue_length_before:
            current_time = self.state.last_time + self.elapsed
            self._updateQueueStats(current_time)

        return self.state

    def timeAdvance(self):
        return self.state.remaining_time

    def outputFnc(self):
        product = self.state.dispatching_product
        machine = self.state.dispatching_to_machine

        if product is None:
            return {}
        if not self.state.dispatch:
            return {}
        
        if machine is None:
            return {self.out_product_sink: [product]}
        else:
            machine = self.state.dispatching_to_machine
            return {self.out_products_machines[machine]: [product]}

    def intTransition(self):
        if self.state.dispatch is False:
            # we just finished waiting for dispatch time
            self.state.dispatch = True
            product = self.state.dispatching_product
            machine = self.state.dispatching_to_machine

            # remove from queue and update queue stats
            self.state.queue.remove(product)
            current_time = self.state.last_time + self.timeAdvance()
            self._updateQueueStats(current_time)

            # if not going to sink update capacity and type if needed
            if machine is not None:
                self.state.machine_capacities[machine] -= product.size
                if self.state.machine_batching_type[machine] is None:
                    self.state.machine_batching_type[machine] = product.product_type

            self.state.remaining_time = 0.0
        else:
            # dispatch was done, try next one
            self.state.dispatching_product = None
            self.state.dispatching_to_machine = None
            self.try_dispatch()

        return self.state

    def getAverageQueueLength(self, current_time):
        """
        Calculate the time-weighted average queue length.

        Args:
            current_time: The current simulation time

        Returns:
            The average queue length over the simulation period

        Note: You must update self.state.total_queue_area and self.state.last_time
              in both extTransition and intTransition whenever the queue length changes.
              Formula: total_queue_area += queue_length * (current_time - last_time)
        """
        time_delta = current_time - self.state.last_time
        total_area = self.state.total_queue_area + len(self.state.queue) * time_delta

        if current_time > 0:
            return total_area / current_time
        return 0.0


class FIFORouter(AbstractRouter):
    """
    FIFO Router: Dispatches products in First-In-First-Out order.
    """

    def __init__(self, machine_names, machine_capacities, routing_time_per_size=30.0):
        super().__init__("FIFORouter", machine_names, machine_capacities, routing_time_per_size)

    def _selectProduct(self, waiting_products):
        return waiting_products[0] if waiting_products else None


class PriorityRouter(AbstractRouter):
    """
    PriorityRouter: Products are dispatched by priority. The priority order is:
        Products further along in their recipe (higher current_step) get priority over newly arrived products. This ensures products already in progress complete their journey.
        Among products at the same step, larger products have priority over smaller products.
        Among products with the same step and size, earlier arrivals get priority.
    """
    def __init__(self, machine_names, machine_capacities, routing_time_per_size=30.0):
        super().__init__("PriorityRouter", machine_names, machine_capacities, routing_time_per_size)

    def _selectProduct(self, waiting_products):
        if not waiting_products:
            return None
        return max(waiting_products,
                   key=lambda p: (p.current_step, p.size, -p.arrival_time))


# ============================================================================
# Machine: Processes products with batch capacity and max wait time
# ============================================================================

@dataclasses.dataclass
class MachineState:
    """
    State of a Machine.

    You will need to track:
    - Products currently in the machine
    - Current mode (e.g., waiting, processing, notifying)
    - Remaining time until processing starts/completes
    """
    products: list = dataclasses.field(default_factory=list)
    mode: str = "idle"
    remaining_time: float = float('inf')
    wait_start_time: float = 0.0

    # Statistics tracking
    total_processing_time: float = 0.0
    total_occupancy_product: float = 0.0
    num_batches: int = 0

    def usedCapacity(self):
        """Calculate how much capacity is currently used."""
        return sum(p.size for p in self.products)

    def __repr__(self):
        return f"MachineState(mode={self.mode}, products={len(self.products)}, used={self.usedCapacity()})"


class Machine(AtomicDEVS):
    """
    Machine processes products in batches.

    Parameters:
        machine_id (str): Identifier for this machine (e.g., 'A', 'B')
        capacity (int): Maximum capacity of the machine
        max_wait_duration (float): Maximum time to wait before processing a non-full batch

    Behavior:
    - Accepts products from router (if capacity allows)
    - IMPORTANT: Can only batch products of the SAME product_type together
      * When receiving a product, validate it matches the existing batch type (if any)
      * Raise ValueError if different types are mixed (this catches Router bugs)
    - Waits for more products or until max_wait_duration expires
    - Processing duration comes from product.processing_times[machine_id]
      * All products in a batch have same type, so same processing time
    - Processes all products in batch
    - Sends processed products back to router

    You need to define appropriate input/output ports and implement the DEVS functions.
    """

    def __init__(self, machine_id, capacity, max_wait_duration):
        super().__init__(f"Machine_{machine_id}")

        self.machine_id = machine_id
        self.capacity = capacity
        self.max_wait_duration = max_wait_duration

        self.base_machine_id = machine_id.split("_")[0]
        self.state = MachineState()

        # Input port
        self.in_product = self.addInPort("in_product")

        # Output ports
        self.out_product = self.addOutPort("out_product")
        self.out_capacity = self.addOutPort("out_capacity")

    def extTransition(self, inputs):
        # remaining time update
        if self.state.mode in ["waiting", "processing"]:
            self.state.remaining_time -= self.elapsed

        # update incoming product
        if self.in_product in inputs:
            product = inputs[self.in_product][0]

            # validate batch type
            if self.state.products:
                cur_batch_type = self.state.products[0].product_type
                product_type = product.product_type
                if product_type != cur_batch_type:
                    raise ValueError(
                        f"Machine {self.machine_id}: Cannot batch product type "
                        f"{product_type}, current batch type {cur_batch_type}"
                    )

            self.state.products.append(product)

            used_capacity = self.state.usedCapacity()

            if used_capacity >= self.capacity:
                # full capacity => start processing
                self.state.mode = "start_processing_full_capacity"
                self.state.remaining_time = 0
            elif self.state.mode == "idle":
                # first product= start waiting
                self.state.mode = "waiting"
                self.state.remaining_time = self.max_wait_duration
                self.state.wait_start_time = self.elapsed
        return self.state

    def timeAdvance(self):
        return self.state.remaining_time

    def outputFnc(self):
        if self.state.mode.startswith("start_processing"):
            return {self.out_capacity: [0]} # notify router not available
        if self.state.mode == "processing":
            return {self.out_product: self.state.products}
        elif self.state.mode == "notifying":
            return {self.out_capacity: [self.capacity]} # notify router available
        return {}

    def intTransition(self):
        if self.state.mode == "waiting":
            # max wait time expired => start processing
            self.state.mode = "start_processing_max_wait_expired"
            self.state.remaining_time = 0

        elif self.state.mode.startswith("start_processing"):
            processing_time = self.state.products[0].processing_times.get(self.base_machine_id)
            if processing_time is None:
                raise ValueError(f"Product has no processing time for machine {self.base_machine_id}")
            self.state.mode = "processing"
            self.state.remaining_time = processing_time

        elif self.state.mode == "processing":
            # processing complete => update statistics
            processing_time = self.state.products[0].processing_times.get(self.base_machine_id)
            used_capacity = self.state.usedCapacity()

            self.state.total_processing_time += processing_time
            self.state.total_occupancy_product += used_capacity * processing_time
            self.state.num_batches += 1

            # clear products and notify router
            self.state.products = []
            self.state.mode = "notifying"
            self.state.remaining_time = 0.0

        elif self.state.mode == "notifying":
            # notification sent => return to idle
            self.state.mode = "idle"
            self.state.remaining_time = float('inf')

        return self.state

    def getStatistics(self, simulation_time):
        """
        Get machine utilization statistics (pre-implemented for performance analysis).
        Returns: (utilization, avg_occupancy, num_batches)
        """
        if simulation_time > 0:
            utilization = self.state.total_processing_time / simulation_time
        else:
            utilization = 0.0

        if self.state.total_processing_time > 0:
            avg_occupancy = self.state.total_occupancy_product / self.state.total_processing_time
        else:
            avg_occupancy = 0.0

        return (utilization, avg_occupancy, self.state.num_batches)