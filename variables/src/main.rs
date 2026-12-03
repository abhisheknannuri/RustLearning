// Notes:
// Variables in Rust:
//      - Variables are immutable by default.
//      - Use `mut` to make a variable mutable.
// Constants in Rust:
//      - Use `const` to define a constant.
//      - Constants are always immutable and must have a type annotation.
//      - Naming Convention: Constants are usually written in uppercase with underscores.

fn main() {
    let mut x = 5;
    println!("The value of x is: {}", x);
    x = 7;
    println!("The value of x is: {}", x);

    // Constants
    const THREE_HOURS_IN_SECONDS: u32 = 3 * 60 * 60;
    println!("Three hours in seconds: {}", THREE_HOURS_IN_SECONDS);
}
