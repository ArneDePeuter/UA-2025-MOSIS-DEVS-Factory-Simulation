from pypdevs.DEVS import AtomicDEVS
from environment import *
import abc
import dataclasses
from typing import Optional
from heapq import heappop, heapify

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
    queues: dict[str, list[Product]] = dataclasses.field(default_factory=dict)  # Products waiting for each machine
    machine_batching_type: dict[str, Optional[int]] = dataclasses.field(default_factory=dict)  # Current batch type per machine
    last_time: float = 0.0  # Time of last state change
    current_time: float = 0.0 # Current time of state change
    total_queue_area: float = 0.0  # Cumulative sum of (queue_length × time_duration)
    average_queue_length: float = 0.0  # Time-weighted average queue length
    dispatching_product: Optional[Product] = None  # Currently dispatching product
    target_machine: Optional[str] = None  # Target machine for dispatching product if None -> sink

    def __init__(self, machine_names: list[str]):
        self.queues = {m_name: [] for m_name in machine_names}
        self.queues["sink"] = []
        self.machine_batching_type = {m_name: None for m_name in machine_names}

    @property
    def total_queue_length(self):
        """Calculate total queue length across all machines."""
        return sum(len(q) for q in self.queues.values())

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
    def __init__(self, name: str, machine_names: list[str], routing_time_per_size: float = 30.0):
        super().__init__(name)
        
        self.machine_names = machine_names
        self.routing_time_per_size = routing_time_per_size  # Time per unit size (e.g., 30 seconds)
        
        self.generator_input_port = self.addInPort("from_generator")
        self.machine_input_ports = {m_name: self.addInPort(f"from_machine_{m_name}") for m_name in machine_names}
        self.machine_notification_ports = {m_name: self.addInPort(f"notifications_machine_{m_name}") for m_name in machine_names}

        self.sink_output_port = self.addOutPort("to_sink")
        self.machine_output_ports = {m_name: self.addOutPort(f"to_machine_{m_name}") for m_name in machine_names}
        
        self.state = RouterState(machine_names=machine_names)
    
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
    
    def extTransition(self, inputs):
        # - Handle products arriving from generator or machines
        # - Update machine availability information if machines notify you
        # - Update queue statistics when queue length changes
        # - Decide if you can dispatch a product
        self.state.current_time = self.state.last_time + self.timeAdvance()

        new_products: list[Product] = inputs[self.generator_input_port]

        processed_products: dict[str, list[Product]] = {
            m_name: inputs[port] for m_name, port in self.machine_input_ports.items() if port in inputs
        }

        machine_notifications = {
            m_name: inputs[port] for m_name, port in self.machine_notification_ports.items() if port in inputs
        }

        # reset batching type if machine is empty
        for m_name, _ in machine_notifications.items():
            self.state.machine_batching_type[m_name] = None

        # Enqueue new products to appropriate queues
        for product in new_products:
            next_machine = product.recipe[0]
            self.state.queues[next_machine].append(product)

        # Enqueue processed products to their next destination
        for m_name, products in processed_products.items():
            for product in products:
                product.current_step += 1
                if product.current_step >= len(product.recipe):
                    self.state.queues["sink"].append(product)
                else:
                    next_machine = product.recipe[product.current_step]
                    self.state.queues[next_machine].append(product)

        # Update total queue area if queue lengths changed
        if processed_products or new_products:
            self.update_total_queue_area()

        # Decide which product to dispatch next
        enabled_product_types = [(k,v) for k, v in self.state.machine_batching_type.items() if v is not None]
        selection_candidates = []
        if len(enabled_product_types) == 0:
            selection_candidates = [candidate for queue in self.state.queues.values() for candidate in queue]
        else:
            for m_name, batching_type in enabled_product_types:
                selection_candidates.extend([p for p in self.state.queues[m_name] if p.product_type == batching_type])

        candidate_product = self._selectProduct(selection_candidates)
        if candidate_product is not None:
            if candidate_product in self.state.queues["sink"]:
                target_machine = None
            else:
                target_machine = candidate_product.recipe[candidate_product.current_step]
                self.state.machine_batching_type[target_machine] = candidate_product.product_type
            self.state.dispatching_product = candidate_product
            self.state.target_machine = target_machine

        return self.state

    def timeAdvance(self):
        # Return routing time (product.size × routing_time_per_size) if dispatching,
        # otherwise return inf when idle
        if self.state.dispatching_product is not None:
            return self.state.dispatching_product.size * self.routing_time_per_size
        return float('inf')

    def outputFnc(self):
        # Output product to appropriate machine or sink
        if self.state.dispatching_product is None:
            return {}
        
        product = self.state.dispatching_product
        if self.state.target_machine is None:
            return {self.sink_output_port: [product]}
        return {self.machine_output_ports[self.state.target_machine]: [product]}
    
    @property
    def current_time(self):
        return self.state.last_time + self.timeAdvance()
    
    def intTransition(self):
        # Update state after dispatching a product
        # - Update queue statistics when queue length changes
        
        if self.state.dispatching_product is not None:
            # Remove dispatched product from queue
            product = self.state.dispatching_product
            if self.state.target_machine is not None:
                self.state.queues[self.state.target_machine].remove(product)
                self.update_total_queue_area()
                self.state.target_machine = None
            self.state.dispatching_product = None

        self.state.last_time = self.state.current_time
        self.state.current_time = None
        self.state.average_queue_length = self.getAverageQueueLength()

        return self.state
    
    def update_total_queue_area(self):
        current_time = self.current_time
        last_time = self.state.last_time
        self.state.total_queue_area += self.state.total_queue_length * (current_time - last_time)
        self.state.last_time = current_time
    
    def getAverageQueueLength(self):
        """
        Calculate the time-weighted average queue length.
        
        Returns:
            The average queue length over the simulation period
        
        Note: You must update self.state.total_queue_area and self.state.last_time 
              in both extTransition and intTransition whenever the queue length changes.
              Formula: total_queue_area += queue_length * (current_time - last_time)
        """
        if (current_time := self.current_time) > 0:
            return self.state.total_queue_area / current_time
        return 0.0
    

class FIFORouter(AbstractRouter):
    """
    FIFO Router: Dispatches products in First-In-First-Out order.
    """
    def __init__(self, machine_names, routing_time_per_size=30.0):
        super().__init__("FIFORouter", machine_names, routing_time_per_size)
    
    def _selectProduct(self, waiting_products: list[Product]) -> Optional[Product]:
        if waiting_products:
            return waiting_products[0]
        return None


class PriorityRouter(AbstractRouter):
    """
    PriorityRouter: Products are dispatched by priority. The priority order is:
        Products further along in their recipe (higher current_step) get priority over newly arrived products. This ensures products already in progress complete their journey.
        Among products at the same step, larger products have priority over smaller products.
        Among products with the same step and size, earlier arrivals get priority.
    """
    def __init__(self, machine_names, routing_time_per_size=30.0):
        super().__init__("PriorityRouter", machine_names, routing_time_per_size)
    
    def _selectProduct(self, waiting_products: list[Product]) -> Optional[Product]:
        # Implement priority selection (larger products first)
        if waiting_products:
            # Use a max-heap to get the largest product
            max_heap = heapify([(-p.current_step, -p.size, p.arrival_time, p) for p in waiting_products])
            return heappop(max_heap)[-1]  # Return the product with highest priority
        return None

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
    # Statistics tracking
    total_processing_time: float = 0.0  # Total time spent processing
    total_occupancy_product: float = 0.0  # Sum of (capacity_used * processing_duration)
    num_batches: int = 0  # Number of batches processed
    
    def __init__(self, capacity):
        # TODO: Initialize your machine state
        # Note: Statistics are already initialized above
        pass
    
    def usedCapacity(self):
        """Calculate how much capacity is currently used."""
        # TODO: Sum up sizes of products in the machine
        pass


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
        
        # Parameters
        self.machine_id = machine_id
        self.capacity = capacity
        self.max_wait_duration = max_wait_duration
        
        # State
        self.state = MachineState(capacity)
        
        # TODO: Define input ports (from router)
        
        # TODO: Define output ports (back to router, and to notify availability)
    
    def extTransition(self, inputs):
        # TODO: Implement external transition
        # - Handle incoming products from router
        # - Update remaining time if already waiting
        # - Decide when to start processing
        pass
    
    def timeAdvance(self):
        # TODO: Return appropriate time based on current mode
        pass
    
    def outputFnc(self):
        # TODO: Output processed products or availability notifications
        pass
    
    def intTransition(self):
        # TODO: Update state after processing or notifying. Also update statistics.
        pass
    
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

